"""Focused tests for workflow_clients/fleet_sources.py, SQLite fleet-view, and deterministic coordinator-digest."""
import datetime
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest

from sqlite_fixture import add_thread, add_wait, add_workflow, make_db, pr_obj, set_payload

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
import inproc  # noqa: E402

WC = REPO / "dot_local/share/agent-harness/workflow_clients"
if str(WC) not in sys.path:
    sys.path.insert(0, str(WC))
import fleet_sources as fs  # noqa: E402

FLEET_VIEW = REPO / "dot_local/bin/executable_fleet-view"
loader = importlib.machinery.SourceFileLoader("fleet_view_mod", str(FLEET_VIEW))
fleet_view_mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(fleet_view_mod)
DIGEST = REPO / "dot_local/bin/executable_coordinator-digest"
NOW = datetime.datetime(2026, 12, 20, 14, 0, 50, tzinfo=datetime.timezone.utc)
NOW_ISO = "2026-12-20T14:00:50Z"
SHA = "d" * 40
EMPTY_STATE = "# Coordinator State\n\nNone.\n"


def call_args(source, name):
    """The arguments of every `name(...)` call in TypeScript source, each as its text. Only as much syntax as these calls use."""
    for call in re.finditer(r"(?<![\w.])%s\(" % re.escape(name), source):
        args, start, depth, at = [], call.end(), 0, call.end()
        while depth >= 0:
            string = re.compile(r'"(?:[^"\\]|\\.)*"|`[^`]*`').match(source, at)
            at = string.end() if string else at + 1
            char = "" if string else source[at - 1]
            if (char == "," and depth == 0) or (char in tuple(")]}") and depth == 0):
                args.append(source[start:at - 1].strip())
                start = at
            depth += (char in tuple("([{")) - (char in tuple(")]}"))
        yield call.start(), args


def outcome_words(source, at, arg):
    """The words an outcome argument can be, empty when they are not written there. A variable is read from its nearest `const` above the call.
    In `x === "word"` the word is compared, not written."""
    if re.search(r"(?:^|[?:] )[a-z]\w*$", arg):
        found = re.findall(r"const %s = (.+);" % re.search(r"\w+$", arg)[0], source[:at])
        arg += found[-1] if found else ""
    return set(re.findall(r'["`]([a-z][\w:${}-]*)["`]', re.sub(r'[!=]== "[^"]*"', "", arg)))


class FleetSourcesPure(unittest.TestCase):
    def test_parse_since_accepts_expected_formats_and_rejects_garbage(self):
        self.assertEqual(fs.parse_since("24h", NOW), NOW - datetime.timedelta(hours=24))
        self.assertEqual(fs.parse_since("30m", NOW), NOW - datetime.timedelta(minutes=30))
        self.assertEqual(fs.parse_since("7d", NOW), NOW - datetime.timedelta(days=7))
        self.assertEqual(fs.parse_since("24 hours ago", NOW), NOW - datetime.timedelta(hours=24))
        self.assertEqual(fs.parse_since("2 days ago", NOW), NOW - datetime.timedelta(days=2))
        self.assertEqual(fs.parse_since("2026-12-20T10:00:00Z", NOW), datetime.datetime(2026, 12, 20, 10, 0, tzinfo=datetime.timezone.utc))
        for bad in ("", "0h", "-5m", "1000000000d", "not-a-time", "yesterday 25:00"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    fs.parse_since(bad, NOW)

    def test_yesterday_and_plain_dates_are_the_owners_local_day(self):
        """18:30 on the 20th in Los Angeles is already the 21st in UTC. "yesterday" is still the 19th."""
        script = "import datetime as d, sys; sys.path.insert(0, sys.argv[1]); import fleet_sources as fs\n" \
                 "now = d.datetime(2026, 12, 21, 2, 30, tzinfo=d.timezone.utc)\n" \
                 "print(*(fs.utc_stamp(fs.parse_since(t, now))[:16] for t in sys.argv[2:]))"
        for zone, want in (("America/Los_Angeles", ["2026-12-19T08:00", "2026-12-19T17:30", "2026-12-19T08:00", "2026-12-19T09:30"]),
                           ("UTC", ["2026-12-20T00:00", "2026-12-20T09:30", "2026-12-19T00:00", "2026-12-19T09:30"])):
            with self.subTest(zone=zone):
                out = subprocess.run([sys.executable, "-c", script, str(WC), "yesterday", "yesterday 09:30", "2026-12-19", "2026-12-19T09:30"],
                                     env={**os.environ, "TZ": zone}, capture_output=True, text=True, check=True).stdout
                self.assertEqual(out.split(), want)

    def test_utc_conversion_outside_datetime_range_is_invalid(self):
        raw = "0001-01-01T00:00:00+01:00"
        self.assertIsNone(fs.parse_time(raw))
        with self.assertRaises(ValueError):
            fs.parse_since(raw, NOW)

    def test_a_window_holds_its_start_and_leaves_its_end_to_the_next_one(self):
        tick = datetime.timedelta(microseconds=1)
        start = NOW - datetime.timedelta(hours=1)
        self.assertEqual([fs.in_window(when, start, NOW) for when in (start - tick, start, NOW - tick, NOW)], [False, True, True, False])
        self.assertTrue(fs.in_window(NOW, start))
        self.assertTrue(fs.in_window(start, until=NOW))

    def test_unreadable_threads_are_counted_and_the_first_three_named(self):
        self.assertIsNone(fs.unreadable_threads_error([]))
        self.assertEqual(fs.unreadable_threads_error(["a"]), "statev2.sqlite: 1 thread could not be decoded: a")
        self.assertEqual(fs.unreadable_threads_error(["a", "b", "c", "d"]), "statev2.sqlite: 4 threads could not be decoded: a, b, c and 1 more")

    def test_is_lead_thread_is_purely_structural_and_filters_non_leads(self):
        ok = {"createdBy": "agent", "lineage": {"parentThreadId": None}}
        for tid in ("mcp:launch:ag", "mcp:codex-1", "thread:deadbeef", "thread:s1234"):
            self.assertTrue(fs.is_lead_thread(tid, ok, coordinator_id="coord-1", steward_ids=frozenset({"st-1"})))
        self.assertFalse(fs.is_lead_thread("coord-1", ok, coordinator_id="coord-1"))
        self.assertFalse(fs.is_lead_thread("st-1", ok, steward_ids=frozenset({"st-1"})))
        self.assertFalse(fs.is_lead_thread("wf-1", {"createdBy": "system", "lineage": {"parentThreadId": None}}))
        self.assertFalse(fs.is_lead_thread("mcp:user", {"createdBy": "user", "lineage": {"parentThreadId": None}}))
        self.assertFalse(fs.is_lead_thread("mcp:child", {"createdBy": "agent", "lineage": {"parentThreadId": "mcp:parent"}}))

    def test_idle_excludes_work_waits_and_pending_tasks(self):
        self.assertTrue(fs.is_idle_thread({"status": "completed"}))
        for status in ("starting", "preparing", "queued", "running", "waiting"):
            self.assertFalse(fs.is_idle_thread({"status": status}))
        self.assertFalse(fs.is_idle_thread({"blockedOnThreadWait": True}))
        self.assertFalse(fs.is_idle_thread({"pendingBackgroundTasks": [{"kind": "agent"}]}))

    def test_is_parked_lead_keeps_active_running_open_pr_and_linked_run_leads_visible(self):
        old = "2026-12-17T10:00:00Z"
        self.assertTrue(fs.is_parked_lead({"updatedAt": old, "status": "completed", "pullRequests": []}, NOW))
        self.assertFalse(fs.is_parked_lead({"updatedAt": old, "status": "running", "pullRequests": []}, NOW))
        self.assertFalse(fs.is_parked_lead({"updatedAt": old, "status": "completed", "pullRequests": fs.normalize_prs([pr_obj("o/r", 1)])}, NOW))
        self.assertFalse(fs.is_parked_lead({"updatedAt": old, "status": "completed", "pullRequests": []}, NOW, has_active_run=True))
        self.assertFalse(fs.is_parked_lead({"updatedAt": "2026-12-20T13:00:00Z", "status": "completed", "pullRequests": []}, NOW))

    def test_non_list_pull_requests_are_empty(self):
        for raw in (123, True):
            self.assertEqual(fs.normalize_prs(raw), [])

    def test_only_background_task_objects_keep_a_thread_busy(self):
        agent = {"kind": "agent"}
        for raw, expected in (([None], []), ("bad", []), ([agent], [agent]), ([None, agent], [agent])):
            with self.subTest(raw=raw):
                tasks = fs.normalize_background_tasks(raw)
                self.assertEqual(tasks, expected)
                self.assertEqual(fs.is_idle_thread({"pendingBackgroundTasks": tasks}), not expected)

    def test_open_count_accepts_only_nonnegative_integers_and_keeps_numbered_snapshots(self):
        for count, expected in ((True, 0), (-1, 0), ("3", 0), (2, 2), (None, 0)):
            for prs in ([], [pr_obj("o/r", 1)]):
                with self.subTest(count=count, prs=prs):
                    self.assertEqual(fs.normalize_open_pr_count(fs.normalize_prs(prs), count), max(expected, len(prs)))
        self.assertEqual(fs.normalize_open_pr_count(fs.normalize_prs([pr_obj("o/r", 1, "merged")]), 0), 0)

    def test_workflow_results_accept_only_json_objects(self):
        self.assertEqual(fs.normalize_workflow_result('{"outcome":"completed"}'), {"outcome": "completed"})
        for raw in (None, "bad", "[1]", "true", "42", '"text"'):
            with self.subTest(raw=raw):
                self.assertIsNone(fs.normalize_workflow_result(raw))

    def test_receipts_without_identifiers_preserve_independent_refusals(self):
        receipt = dict(ts=NOW_ISO, action="land", stage="result", outcome="refused")
        first = json.dumps(dict(receipt, repo="o/a", prs=[1], reason="review"))
        second = json.dumps(dict(receipt, repo="o/b", prs=[2], reason="build"))
        parsed = fs.parse_actions_lines([first, second, first])
        self.assertEqual(len(parsed["refused"]), 2)
        self.assertEqual({key: r["reason"] for key, r in parsed["latest_refusal"].items()},
                         {("o/a", 1): "review", ("o/b", 2): "build"})

    def test_merges_without_identifiers_that_differ_only_by_hash_both_count_and_can_be_told_apart(self):
        receipt = dict(ts=NOW_ISO, action="land", stage="result", outcome="merged", repo="o/r", prs=[1])
        lines = [json.dumps(dict(receipt, merge_sha=sha)) for sha in ("a" * 40, "b" * 40, "a" * 40)]
        merged = fs.parse_actions_lines(lines)["merged"]
        self.assertEqual({r["merge_sha"] for r in merged}, {"a" * 40, "b" * 40})
        self.assertEqual(len(merged), 2)
        for rec in merged:
            self.assertEqual(fs.receipt_ids(rec), {"change_id": "", "run": "", "action": "land", "repo": "o/r", "prs": [1],
                                                   "ts": "2026-12-20T14:00:50.000000Z", "outcome": "merged", "merge_sha": rec["merge_sha"],
                                                   "failed_stage": "", "reason_sha256": "e3b0c44298fc1c14"})

    def test_results_without_identifiers_that_differ_in_outcome_stage_or_reason_are_told_apart_without_the_text(self):
        receipt = dict(ts=NOW_ISO, action="land", stage="result", outcome="refused", repo="o/r", prs=[1], failed_stage="review", reason="private one")
        rows = [receipt, dict(receipt, reason="private two"), dict(receipt, failed_stage="build"), dict(receipt, outcome="merged", merge_sha=SHA)]
        parsed = fs.parse_actions_lines([json.dumps(row) for row in rows + rows])
        logged = [json.dumps(fs.receipt_ids(rec)) for rec in parsed["merged"] + parsed["refused"]]
        self.assertEqual((len(parsed["merged"]), len(parsed["refused"])), (1, 3))
        self.assertEqual(len(set(logged)), 4)
        self.assertNotIn("private", "".join(logged))

    def test_a_merge_or_override_without_its_evidence_clears_and_counts_nothing(self):
        base = dict(stage="result", repo="o/r", prs=[7])
        refusal = dict(base, ts="2026-12-20T12:00:00Z", action="land", outcome="refused", change_id="no", reason="review")
        merge = dict(base, ts="2026-12-20T13:00:00Z", action="land", outcome="merged", change_id="m", merge_sha=SHA)
        override = dict(merge, action="owner-override", outcome="approved", change_id="o", card="card-1", reason="owner said yes")
        for name, row, counts in (("merge", merge, 1), ("override", override, 1), ("merge, no hash", dict(merge, merge_sha=None), 0),
                                  ("merge, short hash", dict(merge, merge_sha="d" * 8), 0), ("override, no hash", dict(override, merge_sha=""), 0),
                                  ("override, no card", dict(override, card=None), 0), ("override, blank reason", dict(override, reason=" "), 0)):
            with self.subTest(name=name):
                parsed = fs.parse_actions_lines([json.dumps(refusal), json.dumps(row)])
                self.assertEqual((len(parsed["merged"]), len(parsed["latest_refusal"])), (counts, 1 - counts))

    def test_results_ignored_for_missing_evidence_are_counted_inside_the_window_only(self):
        merge = dict(ts="2026-12-20T13:00:00Z", action="land", stage="result", outcome="merged", change_id="m")
        override = dict(merge, action="owner-override", outcome="approved", merge_sha=SHA, card="card-1")
        rows = [merge, dict(merge, merge_sha="d" * 8), override,
                dict(merge, ts="2026-12-20T12:00:00Z"), dict(merge, ts="2026-12-20T11:59:59Z"), dict(merge, ts=NOW_ISO),
                dict(merge, merge_sha=SHA), dict(override, reason="owner said yes"), dict(merge, outcome="refused"), dict(merge, stage="review")]
        for refusals in (True, False):
            with self.subTest(include_refusals=refusals):
                parsed = fs.parse_actions_lines([json.dumps(row) for row in rows], NOW.replace(hour=12, minute=0, second=0),
                                                include_refusals=refusals, until=NOW)
                self.assertEqual(parsed["ignored"], 4)
        self.assertEqual(fs.parse_actions_lines([])["ignored"], 0)

    def test_a_receipt_with_an_identifier_logs_only_its_identifiers(self):
        rec = {"action": "land", "repo": "o/r", "prs": [1], "ts": NOW_ISO, "merge_sha": "a" * 40}
        for ids in ({"change_id": "c", "run": ""}, {"change_id": "", "run": "r"}):
            with self.subTest(**ids):
                self.assertEqual(fs.receipt_ids(dict(rec, **ids)), dict(ids, action="land"))

    def test_thread_records_are_a_summary_or_the_full_fleet_record(self):
        payload = {"title": "From payload", "settledAt": NOW_ISO, "pullRequests": [pr_obj("o/r", 7)], "blockedOnThreadWait": True,
                   "pendingBackgroundTasks": [{"kind": "agent"}, None], "createdAt": "2026-12-19T00:00:00Z"}
        args = ("t1", "", None, NOW_ISO, payload, "/w", None, "env")
        summary = {"threadId": "t1", "title": "From payload", "settledAt": NOW_ISO, "updatedAt": NOW_ISO}
        self.assertEqual(fs._thread_dict(*args, fleet_details=False), summary)
        self.assertEqual(fs._thread_dict(*args, fleet_details=True), {
            **summary, "workspaceRoot": "/w", "link": "t3-thread://v2/env/t1", "status": "completed",
            "pullRequests": fs.normalize_prs(payload["pullRequests"]), "openPullRequestCount": 1,
            "pendingBackgroundTasks": [{"kind": "agent"}], "blockedOnThreadWait": True, "createdAt": "2026-12-19T00:00:00Z",
        })

    def test_actions_counts_land_and_override_receipts_and_clears_stale_refusal(self):
        cutoff = NOW - datetime.timedelta(hours=24)
        lines = [
            # Old merge outside window
            json.dumps({"ts": "2026-12-18T10:00:00Z", "change_id": "c0", "action": "land", "stage": "result", "outcome": "merged", "repo": "o/r", "prs": [1], "merge_sha": "a" * 40}),
            # Intermediate review row must not count as terminal
            json.dumps({"ts": "2026-12-20T10:00:00Z", "change_id": "c1", "action": "land", "stage": "review", "outcome": "refused", "repo": "o/r", "prs": [2], "reason": "step"}),
            # PR 2 refused then merged -> cleared from latest_refusal
            json.dumps({"ts": "2026-12-20T10:01:00Z", "change_id": "c1", "action": "land", "stage": "result", "outcome": "refused", "repo": "o/r", "prs": [2], "failed_stage": "review", "reason": "old failure"}),
            json.dumps({"ts": "2026-12-20T10:05:00Z", "change_id": "c2", "action": "land", "stage": "result", "outcome": "merged", "repo": "o/r", "prs": [2], "merge_sha": "b" * 40}),
            # Duplicate terminal record counted once; spaced JSON and malformed prs must not crash.
            json.dumps({"ts": "2026-12-20T10:05:00Z", "change_id": "c2", "action": "land", "stage": "result", "outcome": "merged", "repo": "o/r", "prs": [2], "merge_sha": "b" * 40}, indent=None),
            '{"ts": "2026-12-20T10:06:00Z", "change_id": "c-spaced", "action": "land", "stage" : "result", "outcome": "merged", "repo": "o/r", "prs": [5], "merge_sha": "' + "e" * 40 + '"}',
            json.dumps({"ts": "2026-12-20T10:07:00Z", "change_id": "c-bad-prs", "action": "land", "stage": "result", "outcome": "refused", "repo": "o/r", "prs": 99, "failed_stage": "load", "reason": "bad shape"}),
            # Override receipt counts as landed
            json.dumps({"ts": "2026-12-20T11:00:00Z", "change_id": "c3", "action": "owner-override", "stage": "result", "outcome": "approved", "repo": "o/r", "prs": [3], "merge_sha": "c" * 40, "card": "card-3", "reason": "owner said yes"}),
            # PR 4 refused twice with mixed UTC offsets: +02:00 14:30 == 12:30Z (newer than 12:45+01:00 == 11:45Z).
            json.dumps({"ts": "2026-12-20T12:45:00+01:00", "change_id": "c4", "action": "land", "stage": "result", "outcome": "refused", "repo": "o/r", "prs": [4], "failed_stage": "ci", "reason": "first"}),
            json.dumps({"ts": "2026-12-20T14:30:00+02:00", "change_id": "c5", "action": "land", "stage": "result", "outcome": "refused", "repo": "o/r", "prs": [4], "failed_stage": "review", "reason": "second"}),
            # Older refusal appearing AFTER merge in file order must NOT restore stale refusal
            json.dumps({"ts": "2026-12-20T09:00:00Z", "change_id": "c6", "action": "land", "stage": "result", "outcome": "refused", "repo": "o/r", "prs": [2], "failed_stage": "review", "reason": "stale-after-merge"}),
        ]
        parsed = fs.parse_actions_lines(lines, cutoff)
        self.assertEqual(len(parsed["merged"]), 3)
        self.assertEqual(len(parsed["refused"]), 5)
        self.assertNotIn(("o/r", 2), parsed["latest_refusal"])
        self.assertNotIn(("other/repo", 4), parsed["latest_refusal"])
        self.assertEqual(parsed["latest_refusal"][("o/r", 4)]["reason"], "second")
        # Latest refusal must sort first by parsed UTC datetime, not raw timestamp string.
        self.assertEqual(parsed["refused"][0]["change_id"], "c5")

    def test_only_newest_valid_result_per_run_wins_even_in_reverse_order(self):
        def result(ts, outcome, run=""):
            return json.dumps({"ts": ts, "action": "land", "stage": "result", "outcome": outcome,
                               "change_id": "one", "run": run, "repo": "o/r", "prs": [7], "merge_sha": SHA})

        latest = result("2026-12-20T12:00:00Z", "merged")
        lines = [result(NOW_ISO, "invalid"), result("bad", "refused"),
                 result("2026-12-20T13:30:00+02:00", "refused"), latest, latest,
                 result("2026-12-20T12:30:00Z", "refused", "retry"),
                 result("2026-12-20T13:00:00Z", "merged", "final")]
        for order in (lines, reversed(lines)):
            parsed = fs.parse_actions_lines(order)
            self.assertEqual([r["run"] for r in parsed["merged"]], ["final", ""])
            self.assertEqual([r["run"] for r in parsed["refused"]], ["retry"])
            self.assertEqual(parsed["latest_refusal"], {})

    def test_merge_beats_refusal_at_the_same_instant_in_either_file_order(self):
        receipt = dict(run="one", change_id="change", action="land", stage="result", repo="o/r", prs=[7], merge_sha=SHA)
        refused = json.dumps(dict(receipt, ts="2026-12-20T13:00:00+01:00", outcome="refused"))
        merged = json.dumps(dict(receipt, ts="2026-12-20T12:00:00Z", outcome="merged"))
        for lines in ([refused, merged], [merged, refused]):
            with self.subTest(first=lines[0]):
                parsed = fs.parse_actions_lines(lines)
                self.assertEqual([r["outcome"] for r in parsed["merged"]], ["merged"])
                self.assertEqual(parsed["refused"], [])
                self.assertEqual(parsed["latest_refusal"], {})

    def test_receipt_line_for_overrides_and_missing_pr_numbers(self):
        self.assertEqual(fs.format_receipt_line({"action": "owner-override", "repo": "o/r", "prs": [3, 4],
                                                 "merge_sha": "123456789"}),
                         "- override o/r [#3](https://github.com/o/r/pull/3), [#4](https://github.com/o/r/pull/4) (`12345678`)")
        self.assertEqual(fs.format_receipt_line({"action": "land", "repo": "", "prs": [3], "merge_sha": ""}),
                         "- merged #3")
        self.assertEqual(fs.format_receipt_line({"action": "land", "repo": "", "prs": [], "merge_sha": "",
                                                 "change_id": "abcdefghij"}), "- merged abcdefgh")

    # Every outcome a watchdog or steward run writes that the digest shows. The words it leaves out are fs.ROUTINE_OUTCOMES.
    SHOWN_OUTCOMES = {
        # Somebody has to look, or an answer was given.
        "alerted:${choice}", "alert-timeout", "flagged", "flag-timeout", "flag-answered:${choice}", "hold-expired", "unmatched",
        # A notice or a card did not reach anybody, or nobody can tell.
        "notify-failed", "notify-skipped", "not-sent", "notice-unsent", "send-error", "delivery-error", "readback-failed", "receipt-unconfirmed",
        "retry-next-scan",
        # A check or a steward could not do its job, or a gate is not watched as it should be.
        "unavailable", "judge-error", "precheck-failed", "precheck-unavailable", "config-failed", "turn-failed", "thread-reuse-failed", "thread-model-not-set",
        "incomplete", "report-failed", "deliver-failed", "ack-failed", "threads-file-corrupt", "gate-movers-missing", "gates-untracked",
        "gates-table-missing", "gate-duplicate", "gate-track-miss", "error",
    }

    def test_every_outcome_a_watchdog_or_steward_writes_is_shown_or_known_as_routine(self):
        flows, clients = REPO / "dot_t3/workflows", WC
        # Where each file names its outcome: the call, and which argument it is. ask-owner.ts writes rows for whichever workflow uses it.
        writers = {flows / "watchdog.ts": {"appendWorkflowLog": 1}, flows / "stewards.ts": {"appendWorkflowLog": 1},
                   clients / "watchdog-scan.ts": {"appendWorkflowLog": 1, "log": 0},
                   clients / "stalled-items.ts": {"openRow": 2, "log": 1, "row": 0}, clients / "ask-owner.ts": {"row": 0}}
        # These write under a workflow name of their own, or only define the writer.
        others = {flows / name for name in ("coordinator-clear.ts", "decision.ts", "land.ts", "review.ts", "vouch.ts")} | {clients / "scheduled-runtime.ts"}
        calls = re.compile(r"\b(?:appendWorkflowLog|appendWorkflowRow|safeWorkflowRow|makeAskOwner)\(")
        found = {path for folder in (flows, clients) for path in folder.glob("*.ts") if calls.search(path.read_text(encoding="utf-8"))}
        self.assertEqual(found, set(writers) | others, "a file that writes workflow rows is new or gone: add it here")

        written, unread = set(), set()
        for path, names in writers.items():
            # The run notifier below this line serves other workflows only.
            source = path.read_text(encoding="utf-8").split("export interface RunStateClaim")[0]
            for name, position in names.items():
                for at, args in call_args(source, name):
                    if args[0] == "name":
                        continue  # link-renew-daily, which is neither a watchdog nor a steward
                    outcome = args[position + (args[0] == "ctx")]
                    words = outcome_words(source, at, outcome)
                    written |= words
                    if not words:
                        unread.add((path.name, outcome))
        # A liveness row takes its outcome from the saved flag. The rest are the wrappers' own calls, read above where they are used.
        self.assertEqual(unread, {("watchdog-scan.ts", "kind"), ("watchdog-scan.ts", "outcome"), ("stalled-items.ts", "action: string"),
                                  ("stalled-items.ts", "outcome"), ("stalled-items.ts", "action"), ("ask-owner.ts", "outcome")})
        kinds = re.search(r"STALL_FLAG_KINDS = new Set\(\[(.*?)\]\)", (clients / "watchdog-scan.ts").read_text(encoding="utf-8"))[1]
        written |= set(re.findall(r'"([^"]+)"', kinds))
        # The later check of a relay notice writes its row under the workflow that sent the notice, which can be a watchdog or a steward.
        settled = re.search(r"const settledAs = (.+);", (clients / "watchdog-scan.ts").read_text(encoding="utf-8"))[1]
        written |= outcome_words("", 0, settled)
        # A notice with no receipt takes its outcome from lostNotice.
        lost = re.search(r"function lostNotice\(.*?\n}", (clients / "ask-owner.ts").read_text(encoding="utf-8"), re.S)[0]
        written |= set(re.findall(r'\["([^"]+)", \{', lost))

        self.assertEqual(written - fs.ROUTINE_OUTCOMES, self.SHOWN_OUTCOMES, "sort each new outcome: routine in fleet_sources.py, or shown here")
        self.assertEqual(fs.ROUTINE_OUTCOMES - written, set(), "a routine outcome that nobody writes")

    def test_a_late_notice_is_shown_only_when_it_was_lost(self):
        for settled, shown in (("run-end-notified", []), ("relay-confirmed", []), ("notify-failed", ["notify-failed"])):
            with self.subTest(settled=settled):
                rows = [{"utc": NOW_ISO, "workflow": "steward-x", "outcome": outcome, "nonce": "n1"} for outcome in ("relay-queued-timeout", settled)]
                self.assertEqual([a["outcome"] for a in fs.parse_workflow_alerts([json.dumps(row) for row in rows])], shown)

    def test_an_outcome_nobody_has_sorted_is_shown(self):
        rows = [{"utc": NOW_ISO, "workflow": "watchdog-hourly", "outcome": outcome} for outcome in
                ("brand-new-word", "alert-timeout", "alerted:investigate", "alerted:disable-all", "flag-answered:investigate", None)]
        rows += [{"utc": NOW_ISO, "workflow": "steward-x", "outcome": outcome} for outcome in ("flagged", "turn-failed", "deliver-failed")]
        shown = [a["outcome"] for a in fs.parse_workflow_alerts([json.dumps(row) for row in rows])]
        self.assertEqual(shown, [row["outcome"] or "no outcome" for row in rows])

    def test_an_alert_keeps_its_whole_detail_and_a_cut_one_says_where_the_rest_is(self):
        link = "[the run](https://example.org/%s)" % ("r" * 150)
        whole = "The check failed twice. See %s. Nobody was told." % link
        long = whole + " More detail follows here." * 100
        shown = [a["detail"] for a in fs.parse_workflow_alerts(
            [json.dumps({"utc": NOW_ISO, "workflow": "watchdog-hourly", "outcome": "flagged", "detail": detail}) for detail in (whole, long)])]
        self.assertEqual(shown[0], whole)
        self.assertTrue(shown[1].startswith(whole))
        self.assertTrue(shown[1].endswith("More detail follows here. (more in agent-ops/workflows.jsonl)"), shown[1])

    def test_workflow_alerts_leave_out_routine_rows_and_other_workflows(self):
        cutoff = NOW - datetime.timedelta(hours=24)
        lines = [
            json.dumps({"utc": "2026-12-20T13:00:00Z", "workflow": "watchdog-hourly", "outcome": "quiet"}),
            json.dumps({"utc": "2026-12-20T13:00:00Z", "workflow": "watchdog-hourly", "outcome": "healthy"}),
            json.dumps({"utc": "2026-12-20T13:00:00Z", "workflow": "watchdog-hourly", "outcome": "Quiet"}),
            json.dumps({"utc": "2026-12-20T13:00:00Z", "workflow": "steward-x-list", "outcome": "skipped-disabled"}),
            json.dumps({"utc": "2026-12-20T13:00:00Z", "workflow": "decision", "outcome": "timeout"}),
            json.dumps({"utc": "2026-12-20T13:00:00Z", "workflow": "watchdog-hourly", "outcome": "alerted:ack", "detail": "2 faults"}),
        ]
        alerts = fs.parse_workflow_alerts(lines, cutoff)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["detail"], "2 faults")

    def test_only_possible_alert_lines_are_parsed(self):
        for workflow, outcome, expected in (("watchdog-hourly", "Alerted:ACK", True), ("steward-x-list", "failed", True),
                                            ("watchdog-hourly", "quiet", False), ("change", "failed", False),
                                            ("watchdog-hourly", "brand-new-word", True), ("watchdog-hourly", None, True)):
            row = {"workflow": workflow, "outcome": outcome}
            for separators in ((",", ":"), (", ", ": ")):
                with self.subTest(workflow=workflow, outcome=outcome, separators=separators):
                    self.assertIs(fs.may_hold_alert(json.dumps(row, separators=separators)), expected)

    def test_digest_groups_refusals_with_the_newest_stage_and_reason(self):
        refused = [
            {"repo": "o/r", "prs": [7], "failed_stage": "review", "reason": "missing proof"},
            {"repo": "o/r", "prs": [7], "failed_stage": "build", "reason": "compile error"},
        ]
        text = fs.format_digest("24h", NOW - datetime.timedelta(days=1), NOW,
                                landed=[], refused=refused, closed_leads=[], decisions=[], alerts=[], fyis=[])
        self.assertEqual([line for line in text.splitlines() if line.startswith("- refused")],
                         ["- refused o/r #7 (2×, latest at review): missing proof"])

    def test_digest_prints_refusal_reasons_and_notes_with_their_links_whole(self):
        link = "https://github.com/o/r/pull/7#pullrequestreview-" + "9" * 90
        reason = "Address review findings for #7: See [the review](%s). The proof is missing." % link
        note = "Merged the slice. " * 20 + "Read %s before Monday." % link
        long = {"repo": "o/r", "prs": [8], "failed_stage": "build", "reason": "It broke. " * 200, "change_id": "c8"}
        text = fs.format_digest("24h", NOW - datetime.timedelta(days=1), NOW, landed=[],
                                refused=[{"repo": "o/r", "prs": [7], "failed_stage": "review", "reason": reason, "change_id": "c7"}, long],
                                closed_leads=[], decisions=[], alerts=[], fyis=[{"id": "abcd1234", "text": note}])
        lines = text.splitlines()
        self.assertIn("- refused o/r #7 at review: See [the review](%s). The proof is missing." % link, lines)
        self.assertIn("- `[abcd1234]` " + note, lines)
        self.assertTrue(next(line for line in lines if "#8" in line).endswith("It broke. (more in `change replay c8`)"))

    def test_note_ids_and_short_lines_at_their_limits(self):
        for text, expected in (("Check backup job", "0681d5e3"), ("Café  note", "1fc84b3a"), ("Café note", "1fc84b3a")):
            with self.subTest(text=text):
                self.assertEqual(fs.fyi_id(text), expected)
        for text, expected in (("abcde", "abcde"), ("abcdef", "abcd…"), ("abc def", "abc…"), (" a\n b ", "a b"), ("", ""), (None, "")):
            with self.subTest(text=text):
                self.assertEqual(fs.short_line(text, 5), expected)

    def test_state_freshness_compares_at_datetime_precision(self):
        cutoff = NOW - datetime.timedelta(minutes=1)
        self.assertEqual(fs.state_freshness(None, cutoff, NOW), (None, None, None))
        self.assertEqual(fs.state_freshness(cutoff.timestamp() - 0.00000025, cutoff, NOW),
                         (cutoff, 60, False))
        older = cutoff - datetime.timedelta(microseconds=1)
        self.assertEqual(fs.state_freshness(older.timestamp(), cutoff, NOW), (older, 60, True))

    def test_unsent_fyis_are_read_when_the_heading_has_words_after_it(self):
        for suffix in ("", " (for next digest)", " (since 2026-12-14 06:00 UTC)", ": since Monday"):
            with self.subTest(suffix=suffix):
                text = f"# State\n## Conversations\n- Not this\n## Unsent FYIs{suffix}\n- First\n- Second\n  goes on\n## Next\n- Nor this\n"
                self.assertEqual([item["text"] for item in fs.parse_unsent_fyis(text)], ["First", "Second goes on"])
        self.assertEqual(fs.parse_unsent_fyis("## Unsent FYIsmore\n- Other section\n"), [])

    def test_a_note_keeps_its_later_paragraphs(self):
        text = "## Unsent FYIs\n- First\n\n  goes on\n  here\n\n- Second\n\nNot a note\n"
        self.assertEqual([item["text"] for item in fs.parse_unsent_fyis(text)], ["First goes on here", "Second", "Not a note"])

    def test_text_that_is_not_a_bullet_is_a_note_of_its_own_in_file_order(self):
        cases = {
            "a paragraph before the first bullet": ("Read this\nfirst\n\n- One\n", ["Read this first", "One"]),
            "a paragraph between bullets": ("- One\n\nIn between\nstill\n\n- Two\n", ["One", "In between still", "Two"]),
            "a paragraph right before a bullet": ("Before\n- One\n", ["Before", "One"]),
            "two paragraphs": ("First\n\nSecond\n", ["First", "Second"]),
            "a sub-heading": ("- One\n### Later\ntext under it\n- Two\n", ["One", "### Later", "text under it", "Two"]),
            "an indented line after a sub-heading": ("### Later\n\n  text\n", ["### Later", "text"]),
            "a PR number is not a heading": ("- One\n#12 goes on\n", ["One #12 goes on"]),
            "None.": ("None.\n", []),
            "None. as a bullet": ("- None.\n", []),
            "an empty section": ("\n\n", []),
            "an empty bullet": ("-\n", []),
            "None. inside a sentence": ("None. But read this\n", ["None. But read this"]),
        }
        for name, (section, notes) in cases.items():
            with self.subTest(name=name):
                found = fs.parse_unsent_fyis("# State\n## Unsent FYIs\n" + section + "## Next\nNot this\n")
                self.assertEqual(found, [{"id": fs.fyi_id(note), "text": note} for note in notes])

    def test_format_digest_is_quiet_on_zero_signal_round_trips_header_and_notes_overflow(self):
        cutoff = NOW - datetime.timedelta(hours=24)
        quiet = fs.format_digest("24h", cutoff, NOW,
                                 landed=[], refused=[], closed_leads=[], decisions=[], alerts=[], fyis=[])
        self.assertEqual(quiet, "Nothing new since 24h.\n")
        fyis = fs.parse_unsent_fyis("# State\n## Unsent FYIs\n- First note\n- None.\n")
        self.assertEqual(len(fyis), 1)
        # Unchanged note older than the window must stay quiet when there is no other signal.
        older_mtime = (NOW - datetime.timedelta(hours=30)).timestamp()
        quiet_stale = fs.format_digest("24h", cutoff, NOW,
                                       landed=[], refused=[], closed_leads=[], decisions=[], alerts=[], fyis=fyis,
                                       state_mtime=older_mtime)
        self.assertEqual(quiet_stale, "Nothing new since 24h.\n")
        # Inside the requested window (14h ago inside 24h window): shown without arbitrary >12h flag, header round-trips parse_since.
        inside_mtime = (NOW - datetime.timedelta(hours=14)).timestamp()
        text = fs.format_digest("24h", cutoff, NOW,
                                landed=[], refused=[], closed_leads=[], decisions=[], alerts=[], fyis=fyis,
                                state_mtime=inside_mtime)
        self.assertNotIn("stale >12h", text)
        self.assertIn("unverified", text)
        self.assertIn(f"`[{fyis[0]['id']}]`", text)
        header_match = re.search(r"\((\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z)\)", text.splitlines()[0])
        self.assertIsNotNone(header_match)
        next_cutoff = fs.parse_since(header_match.group(1), NOW)
        self.assertEqual(next_cutoff, NOW)
        prior = json.dumps({"ts": "2026-12-20T14:00:30Z", "change_id": "prior", "action": "land",
                            "stage": "result", "outcome": "merged", "merge_sha": SHA})
        self.assertEqual(fs.parse_actions_lines([prior], next_cutoff)["merged"], [])
        # Older note shown alongside other signal is marked "older than window".
        with_signal = fs.format_digest("24h", cutoff, NOW,
                                       landed=[], refused=[], closed_leads=[{"threadId": "t1", "title": "Lead"}],
                                       decisions=[], alerts=[], fyis=fyis, state_mtime=older_mtime)
        self.assertIn("older than window", with_signal)
        many = [{"runId": f"r{i}", "key": f"k{i}", "choice": "ok"} for i in range(12)]
        overflow = fs.format_digest("24h", cutoff, NOW,
                                    landed=[], refused=[], closed_leads=[], decisions=many, alerts=[], fyis=[])
        self.assertIn("**Decisions (12)**", overflow)
        self.assertIn("→ ok", overflow)
        self.assertIn("- k11 → ok", overflow)

    def test_pull_requests_links_and_refusals_are_repo_specific(self):
        thread = {"pullRequests": fs.normalize_prs([pr_obj("o/r", 7), pr_obj("o/other", 7)])}
        refusals = fs.parse_actions_lines([json.dumps({"ts": NOW_ISO, "action": "land", "stage": "result", "outcome": "refused", "change_id": "c", "run": "r1",
                                                       "repo": "o/r", "prs": [7], "failed_stage": "review", "reason": "missing proof"})])["latest_refusal"]
        self.assertEqual(fleet_view_mod.pull_requests(thread, refusals), (
            "open PRs [#7](https://github.com/o/r/pull/7) (land refused at review: missing proof), "
            "[#7](https://github.com/o/other/pull/7)",
            [{"repo": "o/r", "pr": 7, "change_id": "c", "run": "r1", "action": "land", "failed_stage": "review"}],
        ))
        self.assertEqual(fleet_view_mod.pull_requests({"openPullRequestCount": 2}, refusals), ("2 open PRs", []))

    def test_two_refusals_of_one_change_at_one_stage_are_logged_apart(self):
        thread = {"pullRequests": fs.normalize_prs([pr_obj("o/r", 7)])}
        receipt = {"ts": NOW_ISO, "action": "land", "stage": "result", "outcome": "refused", "repo": "o/r", "prs": [7], "failed_stage": "review"}
        for name, first, second in (("run", {"change_id": "c", "run": "r1"}, {"change_id": "c", "run": "r2"}),
                                    ("time, without identifiers", {}, {"ts": "2026-12-20T14:00:49Z"})):
            with self.subTest(name=name):
                logged = [fleet_view_mod.pull_requests(thread, fs.parse_actions_lines([json.dumps({**receipt, **ids})])["latest_refusal"])[1]
                          for ids in (first, second)]
                self.assertEqual([len(entries) for entries in logged], [1, 1])
                self.assertNotEqual(*logged)

    def test_a_refusal_note_keeps_the_whole_link_and_the_finding(self):
        finding = "See [the review](https://github.com/o/r/pull/2064#pullrequestreview-%s). The proof is missing." % ("9" * 60)
        for prefix in ("Address review findings for #2064: ", "Address review findings for pr-2064: ", ""):
            with self.subTest(prefix=prefix):
                note = fleet_view_mod.format_refusal_note({"failed_stage": "review", "reason": prefix + finding, "change_id": "c1"})
                self.assertEqual(note, " (land refused at review: %s)" % finding)

    def test_a_refusal_note_that_leaves_text_out_says_where_the_rest_is(self):
        reason = "The proof is missing. " + "More detail follows here. " * 200
        for change_id, where in (("c1", "`change replay c1`"), ("", "the action log")):
            with self.subTest(change_id=change_id):
                note = fleet_view_mod.format_refusal_note({"failed_stage": "review", "reason": reason, "change_id": change_id})
                self.assertTrue(note.startswith(" (land refused at review: The proof is missing. "))
                self.assertTrue(note.endswith("follows here. (more in %s))" % where))
        self.assertEqual(fleet_view_mod.format_refusal_note({"failed_stage": "", "reason": ""}), " (land refused at land)")


class EndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="fleet-sources-"))
        cls.db = cls.tmp / "statev2.sqlite"
        (cls.tmp / "environment-id").write_text("env-test\n", encoding="utf-8")
        cls.ops = cls.tmp / "state/agent-ops"
        cls.coord = cls.tmp / "state/coordinator"
        cls.ops.mkdir(parents=True)
        cls.coord.mkdir(parents=True)
        (cls.ops / "coordinator-thread-id").write_text("coord-1\n", encoding="utf-8")
        (cls.ops / "steward-threads.json").write_text(json.dumps({"s": "mcp:steward-1"}), encoding="utf-8")
        cls.state_md = cls.tmp / "STATE.md"
        cls.oi = cls.tmp / "open-items"
        cls.oi.write_text("#!/usr/bin/env python3\nimport json, sys\nprint(json.dumps({'primary':{'missed_count':0,'max_age_h':0,'table_missing':False},'duplicates':0,'unmapped':{'log_rows':0,'open_gates_without_row':0}} if '--measures' in sys.argv else []))\n", encoding="utf-8")
        cls.oi.chmod(cls.oi.stat().st_mode | stat.S_IXUSR)

        con = make_db(cls.db)
        add_thread(con, "coord-1", "p-hq", "Coordinator", "antigravity", "2026-12-20T13:55:00Z")
        add_thread(con, "mcp:steward-1", "p-hq", "Steward", "antigravity", "2026-12-20T13:55:00Z")
        add_thread(con, "workflow:step-1", "p-dot", "Workflow step", "antigravity", "2026-12-20T13:55:00Z", created_by="system")
        add_thread(con, "thread:delegated-1", "p-dot", "Delegated", "codex", "2026-12-20T13:55:00Z", parent="mcp:ag-lead")
        add_thread(con, "mcp:child", "p-dot", "Child", "codex", "2026-12-20T13:55:00Z", parent="mcp:ag-lead")
        add_thread(con, "user-main", "p-hq", "Main", "antigravity", "2026-12-20T13:55:00Z", created_by="user")
        add_thread(con, "mcp:ag-lead", "p-dot", "Dotfiles active lead", "antigravity", "2026-12-20T13:50:00Z",
                   prs=[pr_obj("cartwmic/dotfiles", 2064)], msg="Waiting on review.", run_status="running")
        add_thread(con, "mcp:other-repo-lead", "p-dot", "Other repo lead", "codex", "2026-12-20T13:45:00Z",
                   prs=[pr_obj("cartwmic/other-repo", 2064)], msg="Same PR num.")
        add_thread(con, "mcp:old-pr-lead", "p-dot", "Old open PR lead", "codex", "2026-12-17T09:00:00Z",
                   prs=[pr_obj("cartwmic/dotfiles", 2099)], msg="Open PR keeps me visible.")
        add_thread(con, "mcp:codex-lead", "p-hq", "Codex active lead", "codex", "2026-12-20T13:00:00Z", msg="All good.")
        add_thread(con, "mcp:parked-lead", "p-hq", "Parked 3d lead", "seat-lead", "2026-12-17T10:00:00Z", msg="Parked.")
        add_thread(con, "mcp:run-lead", "p-hq", "Old linked run lead", "codex", "2026-12-17T08:00:00Z", msg="Waiting on run.")
        con.execute("INSERT INTO fixture_rows VALUES ('message', ?)", (json.dumps({
            "thread_id": "mcp:run-lead", "role": "assistant", "created_at": "2026-12-17T09:00:00+02:00",
            "payload_json": json.dumps({"text": "Earlier message."}),
        }),))
        add_thread(con, "mcp:closed-lead", "p-hq", "Closed lead", "codex", "2026-12-20T12:00:00Z", settled_at="2026-12-20T12:00:00Z", msg="Done.")
        # Non-UTC offset: 2026-12-19T13:30:00-01:00 == 2026-12-19T14:30:00Z (inside 24h window from 2026-12-20T14:00:50Z).
        add_thread(con, "mcp:tz-closed-lead", "p-hq", "Offset closed lead", "codex", "2026-12-19T13:30:00-01:00", settled_at="2026-12-19T13:30:00-01:00", msg="TZ done.")
        add_thread(con, "count-only", "p-dot", "Count only", "codex", "2026-12-17T09:00:00Z", openPullRequestCount=2)
        add_workflow(con, "wf-active-1", "vouch", "vouch demo", "running", "2026-12-20T13:00:00Z",
                     detail="checking", reports_to="mcp:run-lead")
        add_workflow(con, "wf-invalid", "change", "change invalid", "running", NOW_ISO, reports_to=["bad"])
        add_workflow(con, "wf-chg-ok", "change", "change ok", "completed", "2026-12-20T10:00:00Z",
                     result={"outcome": "completed"}, ended_at="2026-12-20T10:30:00Z")
        add_workflow(con, "wf-chg-fail", "change", "change fail", "failed", "2026-12-20T09:00:00Z",
                     result={"outcome": "failed"}, ended_at="2026-12-20T09:30:00Z")
        add_workflow(con, "dec-ended-1", "decision", "Ship it?", "completed", "2026-12-20T11:00:00Z",
                     result={"key": "k-ship", "outcome": "answered", "choice": "approve"}, ended_at="2026-12-20T11:30:00Z")
        add_wait(con, "wf-wait-1", "decision", "2026-12-20T13:00:00Z", {"title": "Open card?", "kind": "decision"})
        con.commit()
        con.close()

        (cls.coord / "actions.jsonl").write_text("\n".join([
            json.dumps({"ts": "2026-12-20T11:00:00Z", "change_id": "m1", "run": "merge-run", "action": "land", "stage": "result", "outcome": "merged", "repo": "cartwmic/dotfiles", "prs": [2063], "merge_sha": "d" * 40}),
            json.dumps({"ts": "2026-12-20T12:00:00Z", "change_id": "r1", "run": "refusal-run", "action": "land", "stage": "result", "outcome": "refused", "repo": "cartwmic/dotfiles", "prs": [2064], "failed_stage": "review", "reason": "Address review findings for #2064: astra extras"}),
        ]) + "\n", encoding="utf-8")

        cls.env = {
            **os.environ,
            "AGENT_COORDINATOR_THREAD_ID": "",
            "XDG_STATE_HOME": str(cls.tmp / "state"),
            "FLEET_VIEW_T3_DB": str(cls.db),
            "FLEET_VIEW_HQ_ROOT": "/home/u/.local/share/coordinator-workspace",
            "FLEET_VIEW_STATE": str(cls.ops),
            "FLEET_VIEW_COORDINATOR_DIR": str(cls.coord),
            "FLEET_VIEW_OPEN_ITEMS": str(cls.oi),
            "FLEET_VIEW_LOG": str(cls.ops / "fleet.jsonl"),
            "FLEET_VIEW_NOW": NOW_ISO,
            "COORDINATOR_DIGEST_DB": str(cls.db),
            "COORDINATOR_DIGEST_STATE_MD": str(cls.state_md),
            "COORDINATOR_DIGEST_COORDINATOR_DIR": str(cls.coord),
            "COORDINATOR_DIGEST_NOW": NOW_ISO,
            "DECISION_CLI_LOG": str(cls.ops / "decision-cli.jsonl"),
        }

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, True)

    def setUp(self):
        for p in (self.ops / "fleet.jsonl", self.ops / "decision-cli.jsonl"):
            if p.exists():
                p.unlink()
        self.write_state(EMPTY_STATE, NOW - datetime.timedelta(days=2))

    def write_state(self, text, at):
        self.state_md.write_text(text, encoding="utf-8")
        os.utime(self.state_md, (at.timestamp(), at.timestamp()))

    def read_thread(self, **fields):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "thread.sqlite"
            con = make_db(path)
            add_thread(con, "t", "p-hq", "Lead", "codex", NOW_ISO, **fields)
            con.commit()
            con.close()
            return fs.read_threads_db(path, NOW)["threads"][0]

    def test_last_message_ties_within_a_millisecond_go_to_the_finer_time_then_the_id(self):
        early, late = "2026-12-20T13:00:00.123100Z", "2026-12-20T15:00:00.123200+02:00"
        for name, rows, expected in (
            ("finer time", [("m9", early, "Earlier."), ("m1", late, "Later.")], "Later."),
            ("same time", [("m1", early, "First ID."), ("m2", early, "Second ID.")], "Second ID."),
        ):
            for order in (rows, rows[::-1]):
                with self.subTest(name=name, first=order[0][0]), tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "ties.sqlite"
                    con = make_db(path)
                    add_thread(con, "t", "p-hq", "Lead", "codex", NOW_ISO)
                    con.executemany("INSERT INTO fixture_rows VALUES ('message', ?)", [(json.dumps({
                        "message_id": mid, "thread_id": "t", "role": "assistant", "created_at": at,
                        "payload_json": json.dumps({"text": text}),
                    }),) for mid, at, text in order])
                    con.commit()
                    con.close()
                    self.assertEqual(fs.read_threads_db(path, NOW)["last_messages"], {"t": expected})

    def test_thread_filters_background_tasks(self):
        agent = {"kind": "agent"}
        thread = self.read_thread(pendingBackgroundTasks=[None, agent])
        self.assertEqual(thread["pendingBackgroundTasks"], [agent])
        self.assertFalse(fs.is_idle_thread(thread))

    def test_thread_counts_numbered_open_prs_despite_invalid_count(self):
        thread = self.read_thread(openPullRequestCount="3", prs=[pr_obj("o/r", 1)])
        self.assertEqual(thread["openPullRequestCount"], 1)

    def test_workflow_and_decision_results_are_normalized(self):
        path = self.tmp / "results.sqlite"
        con = make_db(path)
        add_workflow(con, "active", "change", "Build", "running", NOW_ISO, result=[1])
        add_workflow(con, "bad", "decision", "Question", "completed", NOW_ISO, ended_at=NOW_ISO,
                     result={"key": ["bad"], "outcome": {"bad": True}, "choice": ["bad"]})
        con.commit()
        con.close()
        db = fs.read_threads_db(path, NOW)
        active, = db["active_runs"]
        self.assertIsNone(active["result"])
        decision, = db["decisions_ended"]
        self.assertEqual((decision["key"], decision["outcome"], decision["choice"]), ("", "", ""))

    def test_fleet_excludes_agent_coordinator_identified_only_by_environment(self):
        env = dict(self.env, FLEET_VIEW_STATE=str(self.tmp / "no-registry"), AGENT_COORDINATOR_THREAD_ID="coord-1")
        result = inproc.run_script(FLEET_VIEW, env=env, isolated=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        row = json.loads((self.ops / "fleet.jsonl").read_text())
        self.assertNotIn("coord-1", row["open_ids"])
        self.assertIn("mcp:ag-lead", row["open_ids"])

    def test_settling_during_a_read_cannot_put_a_lead_in_both_lists(self):
        path = self.tmp / "snapshot.sqlite"
        writer = make_db(path)
        self.addCleanup(writer.close)
        writer.execute("PRAGMA journal_mode=WAL")
        add_thread(writer, "lead", "p-dot", "In progress", "codex", NOW_ISO)
        writer.commit()

        # Commit on another connection as SQLite returns the original lead row.
        def settle_on_read(cursor, row):
            if "lead" in row:
                writer.execute("""UPDATE fixture_rows SET data = json_set(data, '$.payload_json',
                                  json_set(data->>'$.payload_json', '$.settledAt', ?)) WHERE kind = 'thread'""", (NOW_ISO,))
                writer.commit()
            return row

        def connect(path):
            reader = fs.connect_ro(path)
            reader.row_factory = settle_on_read
            return reader

        first = fs.read_threads_db(path, NOW, connect=connect)
        self.assertEqual([t["threadId"] for t in first["threads"]], ["lead"])
        self.assertEqual(first["closed_leads"], [])
        second = fs.read_threads_db(path, NOW)
        self.assertEqual(second["threads"], [])
        self.assertEqual([t["threadId"] for t in second["closed_leads"]], ["lead"])

    def test_parked_messages_are_optional_but_linked_and_closed_leads_keep_theirs(self):
        messages = fs.read_threads_db(self.db, NOW, include_parked_messages=False)["last_messages"]
        self.assertNotIn("mcp:parked-lead", messages)
        self.assertEqual(messages["mcp:run-lead"], "Waiting on run.")
        self.assertEqual(messages["mcp:closed-lead"], "Done.")
        expanded = fs.read_threads_db(self.db, NOW, include_parked_messages=True)
        self.assertEqual(expanded["last_messages"]["mcp:parked-lead"], "Parked.")

    def test_a_broken_steward_registry_fails_digest_and_marks_both_views_partial(self):
        state = self.tmp / "bad-registry"
        ops = state / "agent-ops"
        ops.mkdir(parents=True)
        registry = ops / "steward-threads.json"
        self.assertEqual(fs.load_steward_ids(ops), (frozenset(), None))
        registry.mkdir()
        ids, error = fs.load_steward_ids(ops)
        self.assertEqual(ids, frozenset())
        self.assertIn("steward-threads.json", error)
        registry.rmdir()
        registry.write_text("{")
        env = dict(self.env, XDG_STATE_HOME=str(state), FLEET_VIEW_STATE=str(ops))
        digest = inproc.run_script(DIGEST, "--since", "1m", env=env, isolated=False)
        self.assertEqual((digest.returncode, digest.stdout), (1, ""))
        self.assertIn("steward-threads.json", digest.stderr)
        row = json.loads((self.ops / "decision-cli.jsonl").read_text())
        self.assertIn("steward-threads.json", row["source_errors"][0])
        for args, code in (([], 0), (["--gate-measures"], 1)):
            view = inproc.run_script(FLEET_VIEW, *args, env=env, isolated=False)
            self.assertEqual(view.returncode, code, view.stderr)
            self.assertIn("steward-threads.json", view.stdout)
            row = json.loads((self.ops / "fleet.jsonl").read_text().splitlines()[-1])
            self.assertEqual(row["outcome"], "partial")
            self.assertIn("steward-threads.json", row["stewards_error"])

    def test_one_bad_id_entry_is_an_error_and_the_good_ids_still_count(self):
        ops = self.tmp / "damaged-ids"
        ops.mkdir()
        registry, coordinator = ops / "steward-threads.json", ops / "coordinator-thread-id"
        self.assertEqual(fs.coordinator_thread_id(ops), ("", None))
        registry.write_text(json.dumps({"a": "mcp:steward-1", "b": 7, "c": ""}))
        self.assertEqual(fs.load_steward_ids(ops), (frozenset({"mcp:steward-1"}), "steward-threads.json: 2 of 3 entries hold no thread ID"))
        for damaged in (b"", b"two words\n", b"\xff"):
            with self.subTest(damaged=damaged):
                coordinator.write_bytes(damaged)
                thread, error = fs.coordinator_thread_id(ops)
                self.assertEqual(thread, "")
                self.assertIn("coordinator-thread-id", error)
                env = dict(self.env, FLEET_VIEW_STATE=str(ops), XDG_STATE_HOME=str(self.tmp / "unused"))
                view = inproc.run_script(FLEET_VIEW, env=env, isolated=False)
                self.assertEqual(view.returncode, 0, view.stderr)
                self.assertIn(error, view.stdout)
                self.assertNotIn("](t3-thread://v2/env-test/mcp:steward-1)", view.stdout)
                row = json.loads((self.ops / "fleet.jsonl").read_text().splitlines()[-1])
                self.assertEqual((row["outcome"], row["coordinator_error"]), ("partial", error))

    def test_invalid_resolve_thread_id_does_not_link_a_run(self):
        db = fs.read_threads_db(self.db, NOW, include_messages=False)
        self.assertEqual(db["run_threads"], {"wf-active-1": "mcp:run-lead"})

    def test_both_modes_include_out_of_order_receipts_only_fleet_tracks_refusals(self):
        path = self.tmp / "tail.jsonl"

        def receipt(change, ts, outcome):
            return json.dumps({"ts": ts, "change_id": change, "action": "land", "stage": "result",
                               "outcome": outcome, "repo": "o/r", "prs": [1], "merge_sha": SHA})

        # An in-window merge precedes more than a chunk of older receipts.
        old = receipt("old", "2026-12-17T10:00:00Z", "refused")
        path.write_text("\n".join([receipt("sentinel", "2026-12-20T14:00:30Z", "merged"), *([old] * 3000),
                                    receipt("ok", "2026-12-20T14:00:05Z", "merged"),
                                    receipt("no", NOW_ISO, "refused")]) + "\n", encoding="utf-8")
        cutoff = NOW - datetime.timedelta(minutes=1)
        fleet, error = fs.read_actions(path, cutoff, include_refusals=True)
        self.assertIsNone(error)
        digest, error = fs.read_actions(path, cutoff, include_refusals=False)
        self.assertIsNone(error)
        self.assertEqual([r["change_id"] for r in fleet["merged"]], ["sentinel", "ok"])
        self.assertEqual([r["change_id"] for r in fleet["refused"]], ["no"])
        for key in ("merged", "refused"):
            self.assertEqual(digest[key], fleet[key])
        self.assertEqual(fleet["latest_refusal"][("o/r", 1)]["change_id"], "no")
        self.assertEqual(digest["latest_refusal"], {})

    def test_old_refusal_is_logged_only_when_displayed(self):
        env = dict(self.env, FLEET_VIEW_NOW="2026-12-22T14:00:00Z")
        result = inproc.run_script(FLEET_VIEW, env=env, isolated=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("land refused at review: astra extras", result.stdout)
        row = json.loads((self.ops / "fleet.jsonl").read_text())
        self.assertEqual(row["refused_24h"], 0)
        self.assertEqual(row["displayed_refusals"], [
            {"repo": "cartwmic/dotfiles", "pr": 2064, "change_id": "r1", "run": "refusal-run", "action": "land", "failed_stage": "review"}])

    def test_connect_ro_refuses_writes(self):
        con = fs.connect_ro(self.db)
        try:
            with self.assertRaises(sqlite3.OperationalError):
                con.execute("CREATE TABLE should_fail (x INT)")
        finally:
            con.close()

    def test_fleet_view_sqlite_discovers_all_instances_counts_land_and_folds_parked(self):
        r = subprocess.run([sys.executable, str(FLEET_VIEW), "--door", "test"], env=self.env, capture_output=True, text=True, check=False, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = r.stdout
        self.assertIn("**Open (7 leads, 4 active in the last day)**", out)
        self.assertIn("[Dotfiles active lead](t3-thread://v2/env-test/mcp:ag-lead)", out)
        self.assertIn("Codex active lead", out)
        self.assertIn("Old open PR lead", out)
        self.assertIn("2 open PRs", next(line for line in out.splitlines() if "Count only" in line))
        self.assertIn("Old linked run lead", out)
        self.assertIn("demo: checking", out)
        self.assertIn("land refused at review: astra extras", out)
        # Same PR number in another repo must NOT inherit cartwmic/dotfiles#2064's refusal.
        other_line = next(line for line in out.splitlines() if "Other repo lead" in line)
        self.assertNotIn("astra extras", other_line)
        self.assertIn("2 leads closed · 1 merged · 1 refused · 1 built · 1 ended without finishing", out)
        self.assertIn("Parked (>24h idle): 1 lead", out)
        self.assertNotIn("Parked 3d lead", out)
        for absent in ("Workflow step", "Delegated", "Child", "Steward", "- Main —"):
            self.assertNotIn(absent, out)

        # --all expands parked leads
        r_all = inproc.run_script(FLEET_VIEW, "--door", "test", "--all", env=self.env, isolated=False)
        self.assertEqual(r_all.returncode, 0, r_all.stderr)
        self.assertIn("Parked 3d lead", r_all.stdout)
        self.assertNotIn("run `fleet-view --all` to list", r_all.stdout)

        rows = [json.loads(l) for l in (self.ops / "fleet.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual((rows[0]["outcome"], rows[0]["open"], rows[0]["merged_24h"], rows[0]["refused_24h"], rows[0]["closed_24h"], rows[0]["show_all"], rows[0]["source"]), ("ok", 7, 1, 1, 2, False, "sqlite"))
        for row in rows:
            self.assertEqual(row["displayed_merges"], [{"change_id": "m1", "run": "merge-run", "action": "land"}])
            self.assertEqual(row["parked_ids"], ["mcp:parked-lead"])
            self.assertEqual((row["parked_count"], row["parked_oldest_s"]), (1, 273650))
        self.assertEqual((rows[1]["show_all"], rows[1]["source"]), (True, "sqlite"))

    def test_coordinator_digest_is_deterministic_never_calls_t3_and_never_mutates_state_md(self):
        original = "# State\n\n## Unsent FYIs\n- Check backup job\n"
        self.state_md.write_text(original, encoding="utf-8")
        old_mtime = (NOW - datetime.timedelta(hours=2)).timestamp()
        os.utime(self.state_md, (old_mtime, old_mtime))
        before = self.state_md.stat().st_mtime_ns

        env = dict(self.env, DECISION_T3_BIN=str(self.tmp / "nonexistent-t3"))
        r = subprocess.run([sys.executable, str(DIGEST)], env=env, capture_output=True, text=True, check=False, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.state_md.read_text(encoding="utf-8"), original)
        self.assertEqual(self.state_md.stat().st_mtime_ns, before)
        self.assertIn("merged cartwmic/dotfiles [#2063](https://github.com/cartwmic/dotfiles/pull/2063)", r.stdout)
        self.assertIn("refused cartwmic/dotfiles #2064", r.stdout)
        self.assertIn("Closed lead", r.stdout)
        self.assertIn("Offset closed lead", r.stdout)
        self.assertIn("k-ship → approve", r.stdout)
        self.assertIn("Check backup job", r.stdout)
        self.assertIn("unverified", r.stdout)

        rec = json.loads((self.ops / "decision-cli.jsonl").read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual((rec["mode"], rec["outcome"], rec["exit"], rec["since"], rec["source_errors"]), ("deterministic", "ok", 0, "24 hours ago", []))
        self.assertEqual(rec["unreadable_thread_ids"], [])
        self.assertEqual(rec["counts"]["landed"], 1)
        self.assertEqual(rec["ids"]["landed"], [{"change_id": "m1", "run": "merge-run", "action": "land"}])
        self.assertEqual(rec["ids"]["refused"], [{"change_id": "r1", "run": "refusal-run", "action": "land"}])
        self.assertNotIn("astra extras", json.dumps(rec))
        self.assertEqual(rec["ids"]["decisions"], [
            {"runId": "dec-ended-1", "choice": "approve", "outcome": "answered", "status": "completed"}])
        self.assertNotIn("Ship it?", json.dumps(rec))
        self.assertEqual(rec["state_age_seconds"], 7200)
        self.assertFalse(rec["state_older_than_window"])
        self.assertIsNotNone(rec["state_mtime"])
        self.assertNotIn("Check backup job", json.dumps(rec))
        self.assertIs(rec["quiet"], False)
        for key in ("fyis_read", "fyis_displayed"):
            self.assertEqual(rec["counts"][key], 1)
            self.assertEqual(rec["ids"][key], [fs.fyi_id("Check backup job")])

        quiet = inproc.run_script(DIGEST, "--since", "1m", env=env, isolated=False)
        self.assertEqual(quiet.returncode, 0, quiet.stderr)
        self.assertEqual(quiet.stdout, "Nothing new since 1m.\n")
        rec = json.loads((self.ops / "decision-cli.jsonl").read_text().splitlines()[-1])
        self.assertIs(rec["state_older_than_window"], True)
        self.assertIs(rec["quiet"], True)
        self.assertEqual((rec["outcome"], rec["exit"]), ("notes-not-shown", 0))
        self.assertEqual((rec["counts"]["fyis_read"], rec["counts"]["fyis_displayed"]), (1, 0))
        self.assertEqual(rec["ids"]["fyis_read"], [fs.fyi_id("Check backup job")])
        self.assertEqual(rec["ids"]["fyis_displayed"], [])

    def test_digest_finds_out_of_order_alerts_and_sorts_by_utc(self):
        state = self.tmp / "alerts"
        ops = state / "agent-ops"
        ops.mkdir(parents=True)
        newer = dict(ts="2026-12-20T13:00:00Z", workflow="watchdog-hourly", action="check", outcome="alerted")
        older = dict(ts="2026-12-20T14:30:00+02:00", workflow="steward-x", action="scan", outcome="failed")
        stale = json.dumps(dict(older, ts="2026-12-17T10:00:00Z"))
        # Older entries fill more than a chunk between the two in-window alerts.
        lines = [json.dumps(older), *([stale] * 3000), json.dumps(dict(newer, detail="private detail"))]
        (ops / "workflows.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
        env = dict(self.env, XDG_STATE_HOME=str(state))
        result = inproc.run_script(DIGEST, "--since", "2h", env=env, isolated=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("**Watchdog & stewards (2)**\n- watchdog-hourly (alerted): private detail\n- steward-x (failed)", result.stdout)
        row = json.loads((self.ops / "decision-cli.jsonl").read_text())
        self.assertEqual(row["ids"]["alerts"], [newer, older])
        self.assertEqual(row["counts"]["alerts"], 2)
        self.assertNotIn("private detail", json.dumps(row))

    def test_a_note_without_the_fyi_heading_says_so_in_the_digest_and_the_log(self):
        missing = "**Coordinator notes: not read.** STATE.md has no `## Unsent FYIs` heading."
        written = (NOW - datetime.timedelta(seconds=30)).timestamp()
        for text, found in (("# State\n## Waiting notes\n- Hidden note\n", False),
                            ("# State\n## Unsent FYIs (for next digest)\n- None.\n", True)):
            with self.subTest(text=text):
                self.state_md.write_text(text)
                os.utime(self.state_md, (written, written))
                result = inproc.run_script(DIGEST, "--since", "1m", env=self.env, isolated=False)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(missing in result.stdout, not found, result.stdout)
                self.assertEqual("Nothing new since 1m." in result.stdout, found, result.stdout)
                row = json.loads((self.ops / "decision-cli.jsonl").read_text().splitlines()[-1])
                self.assertIs(row["state_heading_found"], found)
                self.assertIs(row["quiet"], found)
                self.assertEqual((row["outcome"], row["exit"]), ("ok" if found else "no-notes-heading", 0))

    def test_the_empty_state_is_quiet_and_anything_else_without_the_heading_is_not(self):
        written = NOW - datetime.timedelta(seconds=30)
        for text, quiet in (("# Coordinator State\nNone.\n", True), ("\n# Coordinator State  \n\n\nNone. \n\n", True), ("", False),
                            ("# Coordinator State\n", False), ("# Coordinator State\nNone.\n- A note\n", False),
                            ("# Coordinator State\nNone\n", False)):
            with self.subTest(text=text):
                self.write_state(text, written)
                result = inproc.run_script(DIGEST, "--since", "1m", env=self.env, isolated=False)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout == "Nothing new since 1m.\n", quiet, result.stdout)
                row = json.loads((self.ops / "decision-cli.jsonl").read_text().splitlines()[-1])
                self.assertEqual((row["quiet"], row["outcome"]), (quiet, "ok" if quiet else "no-notes-heading"))

    def test_a_missing_or_unreadable_state_file_is_said_on_screen_and_in_the_log(self):
        for name, damage in (("missing", lambda: None), ("not text", lambda: self.state_md.write_bytes(b"\xff"))):
            with self.subTest(name=name):
                self.state_md.unlink(missing_ok=True)
                damage()
                result = inproc.run_script(DIGEST, "--since", "1m", env=self.env, isolated=False)
                self.assertEqual((result.returncode, result.stdout), (1, ""))
                self.assertIn("STATE.md: ", result.stderr)
                row = json.loads((self.ops / "decision-cli.jsonl").read_text().splitlines()[-1])
                self.assertEqual((row["outcome"], row["quiet"], len(row["source_errors"])), ("cli-error", None, 1))
                self.assertIn("STATE.md: ", row["error"])
                self.assertEqual((row["ids"]["fyis_read"], row["counts"]["fyis_read"]), (None, None))

    def test_the_digest_logs_its_window_the_file_time_and_why_it_failed(self):
        log = self.ops / "decision-cli.jsonl"
        self.write_state("## Unsent FYIs\n- Note\n", NOW - datetime.timedelta(seconds=30, microseconds=-250000))
        inproc.run_script(DIGEST, "--since", "1m", env=self.env, isolated=False)
        row = json.loads(log.read_text().splitlines()[-1])
        self.assertEqual((row["since_utc"], row["until_utc"], row["state_mtime"], row["error"]),
                         ("2026-12-20T13:59:50.000000Z", "2026-12-20T14:00:50.000000Z", "2026-12-20T14:00:20.250000Z", None))
        receipts = self.tmp / "unreadable-receipts"
        (receipts / "actions.jsonl").mkdir(parents=True)
        for args, env, code, why in ((["--since", "never"], {}, 64, "never"), (["--private"], {}, 64, "unrecognized arguments"),
                                     ([], {"COORDINATOR_DIGEST_COORDINATOR_DIR": str(receipts)}, 1, "actions.jsonl"),
                                     (["--ask-coordinator"], {"DECISION_T3_BIN": str(self.tmp / "no-t3")}, 1, "no-t3")):
            with self.subTest(args=args, why=why):
                result = inproc.run_script(DIGEST, *args, env=dict(self.env, **env), isolated=False)
                self.assertEqual(result.returncode, code, result.stderr)
                row = json.loads(log.read_text().splitlines()[-1])
                self.assertIn(why, row["error"])
                self.assertNotIn("--private", row["error"])
                if why == "actions.jsonl":
                    self.assertEqual([row[field][key] for field in ("ids", "counts") for key in ("landed", "refused")], [None] * 4)
                    self.assertIsNone(row["ignored_results"])

    def test_note_rounded_to_cutoff_is_displayed_and_logged_as_fresh(self):
        self.state_md.write_text("## Unsent FYIs\n- Boundary note\n")
        cutoff = NOW - datetime.timedelta(minutes=1)
        ns = int(cutoff.timestamp()) * 1_000_000_000 - 250
        os.utime(self.state_md, ns=(ns, ns))
        self.assertLess(self.state_md.stat().st_mtime, cutoff.timestamp())
        result = inproc.run_script(DIGEST, "--since", "1m", env=self.env, isolated=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Boundary note", result.stdout)
        self.assertNotIn("older than window", result.stdout)
        row = json.loads((self.ops / "decision-cli.jsonl").read_text())
        self.assertIs(row["quiet"], False)
        self.assertIs(row["state_older_than_window"], False)
        self.assertEqual(row["state_age_seconds"], 60)

    def test_digest_header_excludes_an_earlier_receipt_in_the_same_second(self):
        coord = self.tmp / "fractional"
        coord.mkdir()
        receipt = {"ts": "2026-12-20T14:00:50.100Z", "change_id": "recent", "action": "land",
                   "stage": "result", "outcome": "merged", "repo": "o/r", "prs": [7], "merge_sha": SHA}
        (coord / "actions.jsonl").write_text(json.dumps(receipt) + "\n")
        env = dict(self.env, COORDINATOR_DIGEST_COORDINATOR_DIR=str(coord), COORDINATOR_DIGEST_NOW="2026-12-20T14:00:50.900Z")
        first = inproc.run_script(DIGEST, "--since", "1m", env=env, isolated=False)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("merged o/r [#7](https://github.com/o/r/pull/7)", first.stdout)
        header_ts = first.stdout.splitlines()[0].split("(")[1].rstrip(")")
        self.assertEqual(header_ts, "2026-12-20T14:00:50.900000Z")
        followup = inproc.run_script(DIGEST, "--since", header_ts, env=env, isolated=False)
        self.assertEqual(followup.returncode, 0, followup.stderr)
        self.assertEqual(followup.stdout, f"Nothing new since {header_ts}.\n")

    def digest_chain(self, env):
        """Three digests, minutes apart. Each starts at the header time of the one before, as Main does."""
        since, printed = "24h", []
        for now in (NOW_ISO, "2026-12-20T14:05:00Z", "2026-12-20T14:10:00Z"):
            result = inproc.run_script(DIGEST, "--since", since, env=dict(env, COORDINATOR_DIGEST_NOW=now), isolated=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            printed.append(result.stdout)
            if result.stdout.startswith("**Digest since"):
                since = result.stdout.splitlines()[0].split("(")[1].rstrip(")")
        return printed

    def test_a_record_stamped_at_or_after_the_header_time_is_shown_once_by_the_next_digest(self):
        folder = self.tmp / "boundary"
        ops = folder / "agent-ops"
        ops.mkdir(parents=True)
        just_after = "2026-12-20T14:00:50.000001Z"
        con = make_db(folder / "statev2.sqlite")
        alerts, once_by_the_next = [], []
        receipt = dict(action="land", stage="result", repo="o/r", merge_sha=SHA)
        receipts = [dict(receipt, ts="2026-12-20T14:00:00Z", outcome="merged", change_id="before", prs=[70]),
                    # One run refused inside the first window and merged at its end: each digest shows its own half.
                    dict(receipt, ts="2026-12-20T14:00:00Z", outcome="refused", run="retried", prs=[79]),
                    dict(receipt, ts=NOW_ISO, outcome="merged", run="retried", prs=[79])]
        for n, stamp in ((1, NOW_ISO), (2, just_after)):
            receipts += [dict(receipt, ts=stamp, outcome="merged", change_id=f"m{n}", prs=[80 + n]),
                         dict(receipt, ts=stamp, outcome="refused", change_id=f"r{n}", prs=[90 + n])]
            alerts.append(dict(utc=stamp, workflow="watchdog-hourly", outcome="alerted", detail=f"fault {n}"))
            add_thread(con, f"closed-{n}", "p-hq", f"Finished {n}", "codex", stamp, settled_at=stamp)
            add_workflow(con, f"decided-{n}", "decision", "Question", "completed", "2026-12-20T13:00:00Z",
                         result={"key": f"key-{n}", "outcome": "answered", "choice": "yes"}, ended_at=stamp)
            once_by_the_next += [f"pull/{80 + n})", f"refused o/r #{90 + n}", f"fault {n}", f"- Finished {n}", f"key-{n} → yes"]
        con.commit()
        con.close()
        (folder / "actions.jsonl").write_text("".join(json.dumps(row) + "\n" for row in receipts), encoding="utf-8")
        (ops / "workflows.jsonl").write_text("".join(json.dumps(row) + "\n" for row in alerts), encoding="utf-8")

        printed = self.digest_chain(dict(self.env, XDG_STATE_HOME=str(folder), COORDINATOR_DIGEST_DB=str(folder / "statev2.sqlite"),
                                         COORDINATOR_DIGEST_COORDINATOR_DIR=str(folder)))
        expected = {"pull/70)": [1, 0, 0], "refused o/r #79": [1, 0, 0], "pull/79)": [0, 1, 0],
                    **{text: [0, 1, 0] for text in once_by_the_next}}
        self.assertEqual({text: [out.count(text) for out in printed] for text in expected}, expected)
        self.assertEqual(printed[2], "Nothing new since 2026-12-20T14:05:00.000000Z.\n")

    def test_notes_changed_at_or_after_the_header_time_belong_to_the_next_digest(self):
        at = int(NOW.timestamp()) * 1_000_000_000
        note, no_heading = "## Unsent FYIs\n- Boundary note\n", "# State\n- Boundary note\n"
        for name, text, ns, shown in (("at", note, at, "Boundary note"), ("just after", note, at + 1000, "Boundary note"),
                                      ("rounded up to it", note, at - 100, "Boundary note"), ("no heading", no_heading, at, "Coordinator notes: not read.")):
            with self.subTest(name=name):
                self.state_md.write_text(text, encoding="utf-8")
                os.utime(self.state_md, ns=(ns, ns))
                printed = self.digest_chain(self.env)
                self.assertEqual([out.count(shown) for out in printed[:2]], [0, 1])
                rows = [json.loads(line) for line in (self.ops / "decision-cli.jsonl").read_text(encoding="utf-8").splitlines()[-3:]]
                read = 0 if text == no_heading else 1
                self.assertEqual([(r["counts"]["fyis_read"], r["counts"]["fyis_displayed"]) for r in rows[:2]], [(read, 0), (read, read)])
                self.assertEqual([r["outcome"] for r in rows[:2]], ["notes-not-shown", "ok"] if read else ["ok", "no-notes-heading"])
                if read:
                    self.assertEqual(printed[2], "Nothing new since 2026-12-20T14:05:00.000000Z.\n")

    UNREADABLE = "statev2.sqlite: 1 thread could not be decoded: bad"
    UNREADABLE_PAYLOADS = {"open": '{"createdBy": "agent", "settledAt": null', "settled": '{"createdBy": "agent", "settledAt": "%s"' % NOW_ISO, "not an object": "[]"}

    def unreadable_db(self, name):
        """A database with one bad thread row, beside a readable lead and an archived bad row that nobody needs."""
        path = self.tmp / ("unreadable-%s-%s.sqlite" % (name, self.id().rsplit(".", 1)[-1]))
        con = make_db(path)
        add_thread(con, "good", "p-hq", "Readable lead", "codex", NOW_ISO)
        for tid in ("bad", "bad-archived"):
            add_thread(con, tid, "p-hq", "Lost lead", "codex", NOW_ISO)
            set_payload(con, tid, self.UNREADABLE_PAYLOADS[name])
        con.execute("UPDATE fixture_rows SET data = json_set(data, '$.archived_at', ?) WHERE data->>'$.thread_id' = 'bad-archived'", (NOW_ISO,))
        con.commit()
        con.close()
        return str(path)

    def test_the_digest_reports_a_thread_it_cannot_decode_instead_of_quiet(self):
        for name in self.UNREADABLE_PAYLOADS:
            with self.subTest(name=name):
                env = dict(self.env, COORDINATOR_DIGEST_DB=self.unreadable_db(name))
                result = inproc.run_script(DIGEST, "--since", "1m", env=env, isolated=False)
                self.assertEqual((result.returncode, result.stdout), (1, ""))
                self.assertIn(self.UNREADABLE, result.stderr)
                row = json.loads((self.ops / "decision-cli.jsonl").read_text().splitlines()[-1])
                self.assertEqual((row["outcome"], row["quiet"], row["source_errors"]), ("cli-error", None, [self.UNREADABLE]))

    def test_fleet_view_says_a_thread_could_not_be_decoded_and_logs_partial(self):
        for name in self.UNREADABLE_PAYLOADS:
            env = dict(self.env, FLEET_VIEW_T3_DB=self.unreadable_db(name))
            for args, code in (([], 0), (["--gate-measures"], 1)):
                with self.subTest(name=name, args=args):
                    view = inproc.run_script(FLEET_VIEW, *args, env=env, isolated=False)
                    self.assertEqual(view.returncode, code, view.stderr)
                    self.assertIn("(%s. Leads may be missing.)" % self.UNREADABLE, view.stdout)
                    self.assertEqual("Readable lead" in view.stdout, not args)
                    row = json.loads((self.ops / "fleet.jsonl").read_text().splitlines()[-1])
                    self.assertEqual((row["outcome"], row["threads_error"]), ("partial", self.UNREADABLE))

    def test_both_logs_name_every_unreadable_thread_when_the_line_shows_three(self):
        path = self.tmp / "many-unreadable.sqlite"
        con = make_db(path)
        bad = ["bad-%d" % n for n in range(5)]
        payloads = list(self.UNREADABLE_PAYLOADS.values())
        for n, tid in enumerate(bad[::-1]):
            add_thread(con, tid, "p-hq", "Lost lead", "codex", NOW_ISO)
            set_payload(con, tid, payloads[n % len(payloads)])
        con.commit()
        con.close()
        line = "statev2.sqlite: 5 threads could not be decoded: bad-0, bad-1, bad-2 and 2 more"
        env = dict(self.env, COORDINATOR_DIGEST_DB=str(path), FLEET_VIEW_T3_DB=str(path))
        for script, args, code, log in ((DIGEST, ["--since", "1m"], 1, "decision-cli.jsonl"), (FLEET_VIEW, [], 0, "fleet.jsonl"),
                                        (FLEET_VIEW, ["--gate-measures"], 1, "fleet.jsonl")):
            with self.subTest(script=script.name, args=args):
                result = inproc.run_script(script, *args, env=env, isolated=False)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertIn(line, result.stderr if script is DIGEST else result.stdout)
                row = json.loads((self.ops / log).read_text().splitlines()[-1])
                self.assertEqual(row.get("unreadable_thread_ids"), bad)

    def test_fleet_view_fails_closed_on_missing_default_db(self):
        empty_home = self.tmp / "empty-home"
        empty_home.mkdir()
        env_no_db = {k: v for k, v in self.env.items() if k != "FLEET_VIEW_T3_DB"}
        env_no_db["HOME"] = str(empty_home)
        r_miss = inproc.run_script(FLEET_VIEW, "--door", "test", env=env_no_db, isolated=False)
        self.assertEqual(r_miss.returncode, 1)
        self.assertIn("missing", r_miss.stderr)

    def test_invalid_environment_id_cannot_break_digest_or_fleet(self):
        folder = self.tmp / "invalid-environment"
        folder.mkdir()
        (folder / "environment-id").write_bytes(b"\xff")
        db = folder / "statev2.sqlite"
        con = make_db(db)
        add_thread(con, "closed", "p-hq", "Finished", "codex", NOW_ISO, settled_at=NOW_ISO)
        con.commit()
        con.close()
        env = dict(self.env, COORDINATOR_DIGEST_DB=str(db), COORDINATOR_DIGEST_NOW="2026-12-20T14:00:51Z")
        digest = inproc.run_script(DIGEST, env=env, isolated=False)
        self.assertEqual(digest.returncode, 0, digest.stderr)
        self.assertIn("**Closed leads (1)**\n- Finished", digest.stdout)
        self.assertEqual(fs.read_threads_db(db, NOW)["closed_leads"][0]["link"], "")
        summary = fs.read_threads_db(db, NOW, include_open=False, include_runs=False, include_messages=False)
        self.assertEqual(summary["closed_leads"], [
            {"threadId": "closed", "title": "Finished", "settledAt": NOW_ISO, "updatedAt": NOW_ISO}])

    def test_empty_database_requires_only_tables_used_by_each_command(self):
        shared = ("orchestration_v2_projection_threads", "workflow_runs")
        fleet_only = ("projection_projects", "orchestration_v2_projection_runs", "orchestration_v2_projection_messages",
                      "workflow_steps", "workflow_waits")
        for table in shared + fleet_only:
            with self.subTest(table=table):
                db = self.tmp / (table + ".sqlite")
                con = make_db(db)
                con.execute("DROP VIEW " + table)
                con.close()
                env = dict(self.env, COORDINATOR_DIGEST_DB=str(db), FLEET_VIEW_T3_DB=str(db))
                error = "no such table: " + table
                fleet = inproc.run_script(FLEET_VIEW, env=env, isolated=False)
                self.assertEqual((fleet.returncode, fleet.stdout), (1, ""))
                self.assertIn(error, fleet.stderr)
                self.assertIn(error, json.loads((self.ops / "fleet.jsonl").read_text().splitlines()[-1])["error"])
                digest = inproc.run_script(DIGEST, "--since", "1m", env=env, isolated=False)
                if table in shared:
                    self.assertEqual((digest.returncode, digest.stdout), (1, ""))
                    self.assertIn(error, digest.stderr)
                    row = json.loads((self.ops / "decision-cli.jsonl").read_text().splitlines()[-1])
                    self.assertIn(error, row["source_errors"][0])
                else:
                    self.assertEqual(digest.returncode, 0, digest.stderr)
                    self.assertEqual(digest.stdout, "Nothing new since 1m.\n")

    def test_coordinator_digest_reports_unreadable_receipts_instead_of_quiet(self):
        coord = self.tmp / "unreadable"
        (coord / "actions.jsonl").mkdir(parents=True)
        env = dict(self.env, COORDINATOR_DIGEST_COORDINATOR_DIR=str(coord))
        result = inproc.run_script(DIGEST, "--since", "1m", env=env, isolated=False)
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertIn("actions.jsonl", result.stderr)
        self.assertIn("actions.jsonl", json.loads((self.ops / "decision-cli.jsonl").read_text())["source_errors"][0])

    def test_the_digest_says_a_landing_was_ignored_and_logs_how_many(self):
        coord = self.tmp / "ignored"
        coord.mkdir()
        landing = dict(ts="2026-12-20T14:00:30Z", action="land", stage="result", outcome="merged", repo="o/r", prs=[7], change_id="m")
        env = dict(self.env, COORDINATOR_DIGEST_COORDINATOR_DIR=str(coord))
        for name, row, count, said in (("no hash", landing, 1, "**PRs (0 landed · 0 refused)**\n- 1 landing result ignored: its evidence is missing in actions.jsonl\n"),
                                       ("older", dict(landing, ts="2026-12-20T13:00:00Z"), 0, "Nothing new since 1m.\n")):
            with self.subTest(name=name):
                (coord / "actions.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
                result = inproc.run_script(DIGEST, "--since", "1m", env=env, isolated=False)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(result.stdout.endswith(said), result.stdout)
                logged = json.loads((self.ops / "decision-cli.jsonl").read_text().splitlines()[-1])
                self.assertEqual((logged["ignored_results"], logged["quiet"], logged["counts"]["landed"]), (count, not count, 0))

    def test_coordinator_digest_fails_closed_when_db_missing(self):
        env = dict(self.env, COORDINATOR_DIGEST_DB=str(self.tmp / "missing.sqlite"))
        r = inproc.run_script(DIGEST, env=env, isolated=False)
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("Nothing new", r.stdout)
        rec = json.loads((self.ops / "decision-cli.jsonl").read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(rec["outcome"], "cli-error")
        self.assertTrue(rec["source_errors"])
        self.assertIsNone(rec["unreadable_thread_ids"])

    def test_coordinator_digest_rejects_invalid_since_with_exit_64(self):
        r = inproc.run_script(DIGEST, "--since", "banana", env=self.env, isolated=False)
        self.assertEqual(r.returncode, 64)
        self.assertIn("accepted:", r.stderr)

    def test_ask_coordinator_forwards_free_text_without_reading_the_deterministic_clock(self):
        t3 = self.tmp / "t3"
        t3.write_text("""#!/usr/bin/env python3
import json, sys
print(json.dumps({"status": "completed", "reply": sys.stdin.read()}))
""")
        t3.chmod(t3.stat().st_mode | stat.S_IXUSR)
        env = dict(self.env, DECISION_T3_BIN=str(t3), COORDINATOR_DIGEST_NOW="invalid")
        result = inproc.run_script(DIGEST, "--ask-coordinator", "--since", "last Friday", env=env, isolated=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "Digest please: your FYIs since last Friday. Reply with one digest.\n")


if __name__ == "__main__":
    unittest.main()
