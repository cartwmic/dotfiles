"""Focused tests for workflow_clients/fleet_sources.py, and fleet-view over a SQLite database."""
import datetime
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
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
NOW = datetime.datetime(2026, 12, 20, 14, 0, 50, tzinfo=datetime.timezone.utc)
NOW_ISO = "2026-12-20T14:00:50Z"
SHA = "d" * 40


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
    def test_utc_conversion_outside_datetime_range_is_invalid(self):
        raw = "0001-01-01T00:00:00+01:00"
        self.assertIsNone(fs.parse_time(raw))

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
        self.assertEqual(fs.json_object('{"outcome":"completed"}'), {"outcome": "completed"})
        for raw in (None, "bad", "[1]", "true", "42", '"text"'):
            with self.subTest(raw=raw):
                self.assertEqual(fs.json_object(raw), {})

    def test_a_merge_or_override_without_its_evidence_counts_nothing(self):
        base = dict(stage="result", repo="o/r", prs=[7])
        merge = dict(base, ts="2026-12-20T13:00:00Z", action="land", outcome="merged", change_id="m", merge_sha=SHA)
        override = dict(merge, action="owner-override", outcome="approved", change_id="o", card="card-1", reason="owner said yes")
        for name, row, counts in (("merge", merge, 1), ("override", override, 1), ("merge, no hash", dict(merge, merge_sha=None), 0),
                                  ("merge, short hash", dict(merge, merge_sha="d" * 8), 0), ("override, no hash", dict(override, merge_sha=""), 0),
                                  ("override, no card", dict(override, card=None), 0), ("override, blank reason", dict(override, reason=" "), 0)):
            with self.subTest(name=name):
                parsed = fs.parse_actions_lines([json.dumps(row)])
                self.assertEqual((len(parsed["merged"]), len(parsed["refused"])), (counts, 0))

    def test_actions_counts_land_and_override_receipts(self):
        cutoff = NOW - datetime.timedelta(hours=24)
        lines = [
            # Old merge outside window
            json.dumps({"ts": "2026-12-18T10:00:00Z", "change_id": "c0", "action": "land", "stage": "result", "outcome": "merged", "repo": "o/r", "prs": [1], "merge_sha": "a" * 40}),
            # Intermediate review row must not count as terminal
            json.dumps({"ts": "2026-12-20T10:00:00Z", "change_id": "c1", "action": "land", "stage": "review", "outcome": "refused", "repo": "o/r", "prs": [2], "reason": "step"}),
            # PR 2 refused then merged: both rows count, one per list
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
            # An older refusal later in the file
            json.dumps({"ts": "2026-12-20T09:00:00Z", "change_id": "c6", "action": "land", "stage": "result", "outcome": "refused", "repo": "o/r", "prs": [2], "failed_stage": "review", "reason": "stale-after-merge"}),
        ]
        parsed = fs.parse_actions_lines(lines, cutoff)
        self.assertEqual(len(parsed["merged"]), 3)
        self.assertEqual(len(parsed["refused"]), 5)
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

    def test_merge_beats_refusal_at_the_same_instant_in_either_file_order(self):
        receipt = dict(run="one", change_id="change", action="land", stage="result", repo="o/r", prs=[7], merge_sha=SHA)
        refused = json.dumps(dict(receipt, ts="2026-12-20T13:00:00+01:00", outcome="refused"))
        merged = json.dumps(dict(receipt, ts="2026-12-20T12:00:00Z", outcome="merged"))
        for lines in ([refused, merged], [merged, refused]):
            with self.subTest(first=lines[0]):
                parsed = fs.parse_actions_lines(lines)
                self.assertEqual([r["outcome"] for r in parsed["merged"]], ["merged"])
                self.assertEqual(parsed["refused"], [])

    # Every outcome a watchdog or steward run writes that the digest shows. The words it leaves out are fs.ROUTINE_OUTCOMES.
    SHOWN_OUTCOMES = {
        # Somebody has to look, or an answer was given.
        "flagged", "unmatched",
        # A notice or a card did not reach anybody, or nobody can tell.
        "notify-failed", "notify-skipped", "not-sent", "notice-unsent", "notice-retry",
        # A check or a steward could not do its job.
        "unavailable", "precheck-failed", "precheck-unavailable", "config-failed", "turn-failed", "thread-reuse-failed", "thread-model-not-set",
        "incomplete", "report-failed", "deliver-failed", "ack-failed", "threads-file-corrupt", "gate-movers-missing",
    }

    def test_every_outcome_a_watchdog_or_steward_writes_is_shown_or_known_as_routine(self):
        flows, clients = REPO / "dot_t3/workflows", WC
        # Where each file names its outcome: the call, and which argument it is. ask-owner.ts writes rows for whichever workflow uses it.
        writers = {flows / "watchdog.ts": {"appendWorkflowLog": 1}, flows / "stewards.ts": {"appendWorkflowLog": 1},
                   clients / "watchdog-scan.ts": {"appendWorkflowLog": 1, "row": 0},
                   clients / "ask-owner.ts": {"row": 0}}
        # These write under a workflow name of their own, or only define the writer.
        others = {flows / name for name in ("agent-cases.ts", "coordinator-clear.ts", "decision.ts", "land.ts", "review.ts", "vouch.ts")} | {clients / "agent-cases.ts", clients / "scheduled-runtime.ts"}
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
        # These are the wrappers' own calls, read above where they are used.
        self.assertEqual(unread, {("ask-owner.ts", "outcome"), ("watchdog-scan.ts", "outcome")})
        # The later check of a relay notice writes its row under the workflow that sent the notice, which can be a watchdog or a steward.
        settled = re.search(r"const settledAs = (.+);", (clients / "watchdog-scan.ts").read_text(encoding="utf-8"))[1]
        written |= outcome_words("", 0, settled)
        # A notice with no receipt takes its outcome from lostNotice.
        lost = re.search(r"function lostNotice\(.*?\n}", (clients / "ask-owner.ts").read_text(encoding="utf-8"), re.S)[0]
        written |= set(re.findall(r'\["([^"]+)", \{', lost))

        self.assertEqual(written - fs.ROUTINE_OUTCOMES, self.SHOWN_OUTCOMES, "sort each new outcome: routine in fleet_sources.py, or shown here")
        self.assertEqual(set(fs.ROUTINE_OUTCOMES - written), {"confirmed", "superseded", "judged", "left", "skipped", "seen", "suppressed", "carded", "open-carded", "cleared", "open-cleared", "owner-lookup-error", "skipped-transient"}, "a routine outcome that nobody writes")

    def test_a_late_notice_is_shown_only_when_it_was_lost(self):
        for settled, shown in (("run-end-notified", []), ("relay-confirmed", []), ("notify-failed", ["notify-failed"])):
            with self.subTest(settled=settled):
                rows = [{"utc": NOW_ISO, "workflow": "steward-x", "outcome": outcome, "nonce": "n1"} for outcome in ("relay-queued-timeout", settled)]
                self.assertEqual([a["outcome"] for a in fs.parse_workflow_alerts([json.dumps(row) for row in rows])], shown)

    def test_an_outcome_nobody_has_sorted_is_shown(self):
        rows = [{"utc": NOW_ISO, "workflow": "watchdog-hourly", "outcome": outcome} for outcome in
                ("brand-new-word", "alert-timeout", "receipt-unconfirmed", "alerted:investigate", "alerted:disable-all", "flag-answered:investigate", None)]
        rows += [{"utc": NOW_ISO, "workflow": "steward-x", "outcome": outcome} for outcome in ("flagged", "turn-failed", "deliver-failed")]
        shown = [a["outcome"] for a in fs.parse_workflow_alerts([json.dumps(row) for row in rows])]
        self.assertEqual(shown, [row["outcome"] or "no outcome" for row in rows])

    def test_an_alert_shows_the_first_240_characters_of_a_report_on_one_line(self):
        report = ("The check failed twice.\n\n" + "Nobody was told. " * 200)[:3000]
        for detail in (report, "The check failed twice.\n\nNobody was told."):
            with self.subTest(length=len(detail)):
                row = {"utc": NOW_ISO, "workflow": "steward-board-grooming", "outcome": "flagged", "detail": detail}
                self.assertEqual([a["detail"] for a in fs.parse_workflow_alerts([json.dumps(row)])], [" ".join(detail.split())[:240]])

    def test_workflow_alerts_leave_out_routine_rows_and_other_workflows(self):
        cutoff = NOW - datetime.timedelta(hours=24)
        lines = [
            json.dumps({"utc": "2026-12-20T13:00:00Z", "workflow": "watchdog-hourly", "outcome": "quiet"}),
            json.dumps({"utc": "2026-12-20T13:00:00Z", "workflow": "watchdog-hourly", "outcome": "healthy"}),
            json.dumps({"utc": "2026-12-20T13:00:00Z", "workflow": "watchdog-hourly", "outcome": "Quiet"}),
            json.dumps({"utc": "2026-12-20T13:00:00Z", "workflow": "steward-retro", "outcome": "skipped-disabled"}),
            json.dumps({"utc": "2026-12-20T13:00:00Z", "workflow": "decision", "outcome": "timeout"}),
            json.dumps({"utc": "2026-12-20T13:00:00Z", "workflow": "watchdog-hourly", "outcome": "alerted:ack", "detail": "2 faults"}),
        ]
        alerts = fs.parse_workflow_alerts(lines, cutoff)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["detail"], "2 faults")

    def test_only_possible_alert_lines_are_parsed(self):
        for workflow, outcome, expected in (("watchdog-hourly", "Alerted:ACK", True), ("steward-retro", "failed", True),
                                            ("watchdog-hourly", "quiet", False), ("change", "failed", False),
                                            ("watchdog-hourly", "brand-new-word", True), ("watchdog-hourly", None, True)):
            row = {"workflow": workflow, "outcome": outcome}
            for separators in ((",", ":"), (", ", ": ")):
                with self.subTest(workflow=workflow, outcome=outcome, separators=separators):
                    self.assertIs(fs.may_hold_alert(json.dumps(row, separators=separators)), expected)

    def test_unsent_fyis_are_read_when_the_heading_has_words_after_it(self):
        for suffix in ("", " (for next digest)", " (since 2026-12-14 06:00 UTC)", ": since Monday"):
            with self.subTest(suffix=suffix):
                text = f"# State\n## Conversations\n- Not this\n## Unsent FYIs{suffix}\n- First\n- Second\n  goes on\n## Next\n- Nor this\n"
                self.assertEqual(fs.parse_unsent_fyis(text), ["First", "Second goes on"])
        self.assertEqual(fs.parse_unsent_fyis("## Unsent FYIsmore\n- Other section\n"), [])

    def test_a_note_keeps_its_later_paragraphs(self):
        text = "## Unsent FYIs\n- First\n\n  goes on\n  here\n\n- Second\n\nNot a note\n"
        self.assertEqual(fs.parse_unsent_fyis(text), ["First goes on here", "Second", "Not a note"])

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
                self.assertEqual(found, notes)


class EndToEnd(unittest.TestCase):
    def test_writer_rows_are_visible_before_checkpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "active.sqlite"
            con = make_db(path)
            self.addCleanup(con.close)
            self.assertEqual(con.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            con.execute("PRAGMA wal_autocheckpoint=0")
            add_thread(con, "active", "p", "Live", "codex", NOW_ISO, msg="Committed.")
            con.commit()
            con.execute("BEGIN IMMEDIATE")
            add_thread(con, "pending", "p", "Uncommitted", "codex", NOW_ISO)
            self.assertGreater(Path(str(path) + "-wal").stat().st_size, 0)
            self.assertEqual(fs.read_threads_db(path, NOW)["last_messages"], {"active": "Committed."})
            con.rollback()
            con.close()

    def test_source_json_preserves_dates_and_the_python_result_types(self):
        path = self.coord / "actions.jsonl"
        found, error = fs.read_actions(path)
        self.assertIsNone(error)
        self.assertEqual(found["merged"][0]["dt"], NOW.replace(hour=11, minute=0, second=0))
        self.assertEqual(fs.parse_actions_lines(iter(path.read_text().splitlines())), found)
        self.assertIsInstance(fs.load_steward_ids(self.ops)[0], frozenset)

    def test_a_previous_run_cannot_explain_a_silent_interruption(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "history.sqlite"
            con = make_db(path)
            self.addCleanup(con.close)
            add_thread(con, "parent", "p", "Work", "codex", NOW_ISO)
            add_thread(con, "helper", "p", "Helper", "codex", NOW_ISO, parent="parent", msg="Old result")
            con.execute("INSERT INTO fixture_rows VALUES ('run', ?)", (json.dumps({
                "run_id": "new", "thread_id": "helper", "ordinal": 2, "requested_at": NOW_ISO, "status": "interrupted",
            }),))
            con.commit()
            snapshot = fs.read_threads_db(path, NOW)
            self.assertEqual(snapshot["uncertain"], ["Work / Helper: interrupted"])
            self.assertEqual(snapshot["failures"], [])
            con.close()

    if fs._READER:
        def test_resolver_batch_matches_the_callable_in_query_order(self):
            context = dict(needs=[dict(n=3, runId="0123456789", folds=["abcdef0123"])],
                           in_flight={"running": [{"boardKeys": ["TASK-1"], "actors": ["lead"]}]}, now=NOW)
            queries = [[[], "See abcdef01"], [["task-1"], ""], [[], ""], [["TASK-2"], ""]]
            resolve = fs.build_ending_resolver.__wrapped__(**context)
            expected = [list(resolve(*query)) for query in queries]
            self.assertEqual(fs._request(fs._READER, "resolve_endings", [], dict(context, queries=queries)), expected)

        def test_native_wire_and_refusals(self):
            calls = [
                ("read_actions", [self.coord / "actions.jsonl"], {"until": NOW}),
                ("read_workflow_alerts", [self.ops / "workflows.jsonl"], {}),
                ("read_state_fyis", [self.state_md], {}),
                ("load_steward_ids", [self.ops], {}),
                ("coordinator_thread_id", [self.ops], {}),
                ("read_board_handoffs", [self.ops], {}),
                ("read_talk", [self.db, "mcp:ag-lead", NOW], {}),
                ("read_threads_db", [self.db, NOW], {"coordinator_id": "coord-1"}),
                ("build_in_flight", [], {"db": {}, "now": NOW}),
                ("format_in_flight_lines", [{}, NOW], {}),
                ("parse_unsent_fyis", ["## Unsent FYIs\n- One\n- Two"], {}),
                ("has_evidence", [{"action": "land", "outcome": "merged", "merge_sha": SHA}], {}),
            ]
            for name, args, kwargs in calls:
                with self.subTest(function=name):
                    expected = getattr(fs, name).__wrapped__(*args, **kwargs)
                    request = dict(function=name, args=args, kwargs=kwargs)
                    result = subprocess.run([fs._READER], input=json.dumps(request, default=fs._wire_value).encode(), capture_output=True)
                    self.assertEqual((result.returncode, result.stderr), (0, b""))
                    if name == "read_threads_db":
                        actual = json.loads(result.stdout)
                        self.assertGreaterEqual(actual["elapsed_ms"], 0)
                        expected["elapsed_ms"] = actual["elapsed_ms"]
                    wire = json.dumps(expected, default=fs._wire_value, ensure_ascii=False, separators=(",", ":"))
                    self.assertEqual(result.stdout, wire.encode() + b"\n")
            for data in (b"{", b"[]", b'{"function":"unknown","args":[],"kwargs":{}}'):
                result = subprocess.run([fs._READER], input=data, capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue(result.stderr)
                self.assertEqual(result.stdout, b"")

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
        cls.state_md.write_text("# Coordinator State\n\nNone.\n", encoding="utf-8")
        cls.bin = cls.tmp / "bin"
        cls.bin.mkdir()
        for name in ("open-items", "gh"):  # both answer: nothing
            (cls.bin / name).write_text("#!/bin/sh\necho '[]'\n", encoding="utf-8")
            (cls.bin / name).chmod(0o755)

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
                     detail="checking")
        add_workflow(con, "wf-invalid", "change", "change invalid", "running", NOW_ISO)
        add_workflow(con, "wf-chg-ok", "change", "change ok", "completed", "2026-12-20T10:00:00Z",
                     result={"outcome": "completed"}, ended_at="2026-12-20T10:30:00Z")
        add_workflow(con, "wf-chg-fail", "change", "change fail", "failed", "2026-12-20T09:00:00Z",
                     result={"outcome": "failed"}, ended_at="2026-12-20T09:30:00Z")
        add_workflow(con, "dec-ended-1", "decision", "Ship it?", "completed", "2026-12-20T11:00:00Z",
                     result={"key": "k-ship", "outcome": "answered", "choice": "approve"}, ended_at="2026-12-20T11:30:00Z",
                     asked={"key": "k-ship", "decision": "Ship it?", "recommendation": "Yes."})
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
            "FLEET_VIEW_OPEN_ITEMS": str(cls.bin / "open-items"),
            "FLEET_VIEW_LOG": str(cls.ops / "fleet.jsonl"),
            "FLEET_VIEW_NOW": NOW_ISO,
            "FLEET_VIEW_STATE_MD": str(cls.state_md),
            "T3CODE_THREAD_ID": "thread-main",
            "PATH": "%s:%s" % (cls.bin, os.environ["PATH"]),
        }

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, True)

    def setUp(self):
        (self.ops / "fleet.jsonl").unlink(missing_ok=True)

    def view(self, *args, **env):
        """fleet-view's result and its log row."""
        done = inproc.run_script(FLEET_VIEW, *args, env=dict(self.env, **env), isolated=False)
        return done, json.loads((self.ops / "fleet.jsonl").read_text().splitlines()[-1])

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

    def test_a_decision_result_of_the_wrong_shape_is_empty_words(self):
        path = self.tmp / "results.sqlite"
        con = make_db(path)
        add_workflow(con, "bad", "decision", "Question", "completed", NOW_ISO, ended_at=NOW_ISO,
                     result={"key": ["bad"], "outcome": {"bad": True}, "choice": ["bad"]})
        con.commit()
        con.close()
        db = fs.read_threads_db(path, NOW)
        decision, = db["decisions_ended"]
        self.assertEqual((decision["key"], decision["outcome"], decision["choice"]), ("", "", ""))

    def test_the_coordinator_named_only_by_the_environment_is_no_lead(self):
        view, _ = self.view(FLEET_VIEW_STATE=str(self.tmp / "no-registry"), AGENT_COORDINATOR_THREAD_ID="coord-1")
        shot = view.stdout
        self.assertNotIn("/coord-1)", shot)
        self.assertIn("/mcp:ag-lead)", shot)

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

    def test_last_words_cover_open_leads_and_recent_closures(self):
        db = fs.read_threads_db(self.db, NOW)
        self.assertEqual(set(db["last_messages"]), {t["threadId"] for t in db["threads"] + db["closed_leads"]})
        self.assertEqual((db["last_messages"]["mcp:run-lead"], db["last_messages"]["mcp:parked-lead"]), ("Waiting on run.", "Parked."))
        self.assertEqual(db["last_messages"]["mcp:closed-lead"], "Done.")

    def test_an_ended_question_keeps_what_it_was_opened_with(self):
        decision, = fs.read_threads_db(self.db, NOW)["decisions_ended"]
        self.assertEqual(decision["asked"], {"key": "k-ship", "decision": "Ship it?", "recommendation": "Yes."})

    def test_a_broken_steward_registry_marks_both_views_partial(self):
        ops = self.tmp / "bad-registry"
        ops.mkdir()
        registry = ops / "steward-threads.json"
        self.assertEqual(fs.load_steward_ids(ops), (frozenset(), None))
        registry.mkdir()
        ids, error = fs.load_steward_ids(ops)
        self.assertEqual(ids, frozenset())
        self.assertIn("steward-threads.json", error)
        registry.rmdir()
        registry.write_text("{")
        for args, code in (([], 0), (["--gate-measures"], 1)):
            with self.subTest(args=args):
                view, row = self.view(*args, FLEET_VIEW_STATE=str(ops))
                self.assertEqual(view.returncode, code, view.stderr)
                self.assertIn("Could not be read: which threads are the standing agents'", view.stdout)
                self.assertEqual(row["outcome"], "partial")
                self.assertIn("steward-threads.json", row["errors"]["standing"])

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
                view, row = self.view(FLEET_VIEW_STATE=str(ops))
                self.assertEqual(view.returncode, 0, view.stderr)
                self.assertNotIn("/mcp:steward-1)", view.stdout)
                self.assertEqual(row["outcome"], "partial")
                self.assertIn(error, row["errors"]["standing"])

    def test_the_running_jobs_are_read(self):
        db = fs.read_threads_db(self.db, NOW)
        self.assertEqual({run["runId"] for run in db["active_runs"]}, {"wf-active-1", "wf-invalid"})

    def test_a_receipt_out_of_order_is_still_read(self):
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
        found, error = fs.read_actions(path, cutoff)
        self.assertIsNone(error)
        self.assertEqual([r["change_id"] for r in found["merged"]], ["sentinel", "ok"])
        self.assertEqual([r["change_id"] for r in found["refused"]], ["no"])

    def test_connect_ro_refuses_writes(self):
        con = fs.connect_ro(self.db)
        try:
            with self.assertRaises(sqlite3.OperationalError):
                con.execute("CREATE TABLE should_fail (x INT)")
        finally:
            con.close()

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

    def test_fleet_view_says_a_thread_could_not_be_decoded_and_logs_partial(self):
        for name in self.UNREADABLE_PAYLOADS:
            db = self.unreadable_db(name)
            for args, code in ((["--all-sections"], 0), (["--gate-measures"], 1)):
                with self.subTest(name=name, args=args):
                    view, row = self.view(*args, FLEET_VIEW_T3_DB=db)
                    self.assertEqual(view.returncode, code, view.stderr)
                    self.assertIn("Could not be read: some threads.", view.stdout)
                    self.assertEqual((row["outcome"], row["errors"]), ("partial", {"some_threads": self.UNREADABLE}))
                    if args == ["--all-sections"]:
                        self.assertIn("/good)", view.stdout)

    def test_a_missing_default_database_is_said_and_never_shown_as_nothing(self):
        home = self.tmp / "empty-home"
        home.mkdir()
        env = {k: v for k, v in self.env.items() if k != "FLEET_VIEW_T3_DB"}
        for args, code in (([], 0), (["--gate-measures"], 1)):
            with self.subTest(args=args):
                view = inproc.run_script(FLEET_VIEW, *args, env=dict(env, HOME=str(home)), isolated=False)
                self.assertEqual(view.returncode, code)
                self.assertIn("unable to open database file", (self.ops / "fleet.jsonl").read_text().splitlines()[-1])
                if not args:
                    self.assertIn("Could not be read: threads and jobs", view.stdout)
                    self.assertIn("Waits for the owner: at least", view.stdout)

    def test_an_unreadable_environment_id_costs_only_the_link(self):
        folder = self.tmp / "invalid-environment"
        folder.mkdir()
        (folder / "environment-id").write_bytes(b"\xff")
        db = folder / "statev2.sqlite"
        con = make_db(db)
        add_thread(con, "closed", "p-hq", "Finished", "codex", NOW_ISO, settled_at=NOW_ISO)
        con.commit()
        con.close()
        lead, = fs.read_threads_db(db, NOW)["closed_leads"]
        self.assertEqual((lead["title"], lead["link"]), ("Finished", ""))

    def test_a_missing_table_is_named_in_the_log_and_said(self):
        for table in ("orchestration_v2_projection_threads", "workflow_runs", "projection_projects", "orchestration_v2_projection_runs",
                      "orchestration_v2_projection_messages"):
            with self.subTest(table=table):
                db = self.tmp / (table + ".sqlite")
                con = make_db(db)
                con.execute("DROP VIEW " + table)
                con.close()
                view, row = self.view(FLEET_VIEW_T3_DB=str(db))
                self.assertEqual(view.returncode, 0, view.stderr)
                self.assertIn("Could not be read: threads and jobs", view.stdout)
                self.assertIn("no such table: " + table, row["errors"]["threads"])


class InFlight(unittest.TestCase):
    """Real case from 28 Dec 2026: watchdog was the only workflow listed while leads, helpers, and reviewers ran."""

    def test_real_case_in_flight_buckets_and_no_idle_open_chat_as_working(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "statev2.sqlite"
            con = make_db(db_path)
            now = datetime.datetime(2026, 12, 28, 17, 42, 0, tzinfo=datetime.timezone.utc)
            coord_id = "mcp:coord"
            main_id = "thread-main"

            # 1. Watchdog running (previously the ONLY thing in Active jobs)
            add_workflow(con, "wf-wd", "watchdog", "watchdog", "running", "2026-12-28T17:40:00Z")
            # 2. Running lead thread covering TWO board items (AGENT-337, AGENT-612) -> each gets its own line!
            add_thread(
                con, "lead-337", "p-dot", "Our own checks on Gitea (AGENT-337, 612)", "codex", "2026-12-28T17:41:58Z",
                run_status="running",
                prs=[{
                    "repository": "cartwmic/dotfiles", "number": 3074, "url": "https://github.com/cartwmic/dotfiles/pull/3074",
                    "snapshot": {"state": "open", "title": "Fix set-up test"},
                    "watch": {"until": "merged", "checksPending": True, "owedChecks": ["linux-1", "linux-2", "linux-3", "linux-4"], "passed": False, "failedChecks": [], "awaitingApproval": [], "startedAt": "2026-12-28T17:38:00Z"},
                }],
            )
            # 3. Running delegated helper under Coordinator (AGENT-715)
            add_thread(con, "helper-715", "p-hq", "One iMessage to himself (AGENT-715)", "antigravity", "2026-12-28T17:41:55Z", parent=coord_id, run_status="running")
            # 4. Running review workflow with 2 active reviewer agents on dotfiles#3074 (AGENT-759)
            add_workflow(con, "wf-rev-3074", "review", "review 3074", "waiting", "2026-12-28T17:39:00Z",
                         asked={"repo": "cartwmic/dotfiles", "pr": 3074})
            for rname, rtid, rts in (("review-neon", "workflow:rev-neon", "2026-12-28T17:41:50Z"),
                                     ("review-astra", "workflow:rev-astra", "2026-12-28T17:41:52Z")):
                add_thread(con, rtid, "p-dot", f"Review cartwmic/dotfiles#3074 {rname}", "antigravity", rts, created_by="workflow", run_status="running")
                con.execute(
                    "INSERT INTO fixture_rows VALUES ('workflow_step', ?)",
                    (json.dumps({"run_id": "wf-rev-3074", "kind": "agent", "name": rname, "status": "running", "thread_id": rtid, "started_at": rts}),),
                )
            # 5. Running land workflow on dotfiles#3083 (AGENT-573)
            add_workflow(con, "wf-land-3083", "land", "land 3083", "running", "2026-12-28T17:35:00Z",
                         asked={"repo": "cartwmic/dotfiles", "prs": [3083]})
            # 6. Idle lead with watched open PR waiting on CI checks (AGENT-757)
            add_thread(
                con, "lead-757", "p-dot", "Lead: restart reminder (AGENT-757)", "codex", "2026-12-28T17:10:00Z",
                run_status="completed",
                prs=[{
                    "repository": "cartwmic/dotfiles", "number": 3070, "url": "https://github.com/cartwmic/dotfiles/pull/3070",
                    "snapshot": {"state": "open", "title": "Fix restart reminder"},
                    "watch": {"until": "merged", "checksPending": True, "owedChecks": ["linux-1"], "passed": False, "failedChecks": [], "awaitingApproval": [], "startedAt": "2026-12-28T17:00:00Z"},
                }],
            )
            # 6b. Idle non-lead helper thread watching a PR with BOTH failedChecks and checksPending (2-astra-1 & 2-astra-2)
            add_thread(
                con, "helper-idle-watch", "p-dot", "Helper: CI fix (AGENT-760)", "codex", "2026-12-28T17:15:00Z",
                parent="lead-757", run_status="completed",
                prs=[{
                    "repository": "cartwmic/dotfiles", "number": 3088, "url": "https://github.com/cartwmic/dotfiles/pull/3088",
                    "snapshot": {"state": "open", "title": "Helper CI fix"},
                    "watch": {"until": "checks", "checksPending": True, "owedChecks": ["linux-1", "linux-2"], "passed": False, "failedChecks": ["linux-1"], "awaitingApproval": [], "startedAt": "2026-12-28T17:14:00Z"},
                }],
            )
            # 7. Open chat with NOTHING running (completed + blockedOnThreadWait, and a queued-only thread) -> NEVER Running now!
            add_thread(con, "open-idle", "p-hq", "Quiet open chat (AGENT-800)", "codex", "2026-12-28T17:00:00Z", run_status="completed", blockedOnThreadWait=True)
            add_thread(con, "queued-only", "p-hq", "Queued only chat (AGENT-801)", "codex", "2026-12-28T17:41:00Z", run_status="queued")
            # 8. Main's own active turn -> excluded from Running now, BUT a watched PR on it stays visible in Waiting (4-astra-1)
            add_thread(
                con, main_id, "p-hq", "Main", "antigravity", "2026-12-28T17:42:00Z", created_by="user", run_status="running",
                prs=[{
                    "repository": "cartwmic/dotfiles", "number": 3089, "url": "https://github.com/cartwmic/dotfiles/pull/3089",
                    "snapshot": {"state": "open", "title": "Personal watch PR"},
                    "watch": {"until": "checks", "checksPending": True, "owedChecks": ["ci-ok"], "passed": False, "failedChecks": [], "awaitingApproval": [], "startedAt": "2026-12-28T17:40:00Z"},
                }],
            )
            con.commit()
            con.close()

            db = fs.read_threads_db(db_path, now, coordinator_id=coord_id)
            pace_data = {
                "paces": [{"plan": "codex", "left_pct": 75.0, "hours_to_reset": 150.0, "over_pace": True}],
                "held": [{
                    "thread": "lead-337", "plan": "codex", "harness": "codex",
                    "held_since": "2026-12-28T17:33:26Z", "messages": [{"seq": 1}, {"seq": 2}],
                }],
            }
            handoffs = {
                "AGENT-95": {"handoff": "Waits for: the lead that goes on with tests, until AGENT-337", "lead": "lead-337"},
                "AGENT-404": {"handoff": "Waits for: count: 24 hours of alerts, until 2026-12-29", "lead": ""},
                "AGENT-998": {"handoff": "Waits for: deferred work, until 2027-01-25", "lead": ""},
                "AGENT-999": {"handoff": "Waits for: old wait, until 2026-12-20", "lead": ""},
            }
            plane_items = {
                "AGENT-337": {"name": "Reliable CI runners on Gitea and homelab", "state_name": "In Progress"},
                "AGENT-612": {"name": "Offsite backup copy for T3 history", "state_name": "In Progress"},
                "AGENT-715": {"name": "Room on the Mac mini for Mac-only tests", "state_name": "In Progress"},
                "AGENT-759": {"name": "Set-up script test no longer flakes", "state_name": "In Progress"},
                "AGENT-573": {"name": "Small repairs in the agents set-up", "state_name": "In Progress"},
                "AGENT-757": {"name": "Empty-history restart reminds chat of new job", "state_name": "In Progress"},
                "AGENT-760": {"name": "Helper CI fix watched after turn ended", "state_name": "In Progress"},
                "AGENT-761": {"name": "Personal chat watched PR", "state_name": "In Progress"},
                "AGENT-95": {"name": "Full test suite under 120s on GitHub runners", "state_name": "In Progress"},
                "AGENT-404": {"name": "Collapse stewards into plain T3 threads", "state_name": "In Progress"},
                "AGENT-998": {"name": "Deferred backlog item", "state_name": "Backlog"},
                "AGENT-999": {"name": "Already finished item", "state_name": "Done"},
            }
            pr_keys_map = {
                ("github.com", "cartwmic/dotfiles", 3074): ["AGENT-759"],
                ("github.com", "cartwmic/dotfiles", 3083): ["AGENT-573"],
                ("github.com", "cartwmic/dotfiles", 3070): ["AGENT-757"],
                ("github.com", "cartwmic/dotfiles", 3089): ["AGENT-761"],
            }
            inf = fs.build_in_flight(
                db=db, now=now, pace_data=pace_data, handoffs=handoffs, plane_items=plane_items,
                pr_keys_map=pr_keys_map, main_thread_id=main_id, coordinator_id=coord_id,
            )
            # 1-astra-2: multi-item lead (AGENT-337, 612) gets ONE line per board item, each with its own plain title!
            running_by_key = {r["boardKeys"][0]: r for r in inf["running"] if r["boardKeys"]}
            self.assertEqual(set(running_by_key), {"AGENT-337", "AGENT-612", "AGENT-715", "AGENT-759", "AGENT-573"})
            self.assertEqual(running_by_key["AGENT-337"]["title"], "Reliable CI runners on Gitea and homelab")
            self.assertEqual(running_by_key["AGENT-612"]["title"], "Offsite backup copy for T3 history")
            self.assertNotIn("AGENT-800", running_by_key)
            self.assertNotIn("AGENT-801", running_by_key)
            # Reviewer agents collapsed into one line for AGENT-759
            rev_entry = running_by_key["AGENT-759"]
            self.assertEqual(rev_entry["title"], "Set-up script test no longer flakes")
            self.assertIn("reviewer (neon)", rev_entry["actors"])
            self.assertIn("reviewer (astra)", rev_entry["actors"])
            # 1-astra-1 / 2-astra-1 / 2-astra-2 / 4-astra-1 / 4-astra-2:
            # - watched PR with checksPending stays visible alongside active review
            # - idle non-lead helper watch AND asking-chat watch both stay visible
            # - helper naming AGENT-760 does NOT leak its failed check onto parent AGENT-757
            waiting_by_key = {w["boardKeys"][0]: w for w in inf["waiting"] if w["boardKeys"]}
            self.assertEqual(set(waiting_by_key), {"AGENT-757", "AGENT-759", "AGENT-760", "AGENT-761"})
            self.assertEqual(waiting_by_key["AGENT-757"]["reasons"], ["waiting on build/checks for dotfiles#3070 (linux-1)"])
            self.assertIn("dotfiles#3074 (linux-1, linux-2, linux-3, linux-4)", waiting_by_key["AGENT-759"]["reasons"][0])
            self.assertIn("checks failed on dotfiles#3088 (linux-1); still waiting on checks (linux-2)", waiting_by_key["AGENT-760"]["reasons"][0])
            self.assertEqual(waiting_by_key["AGENT-761"]["reasons"], ["waiting on build/checks for dotfiles#3089 (ci-ok)"])
            # Held bucket emits one entry per board item for multi-item lead-337 (title + open PR 3074)
            self.assertEqual([h["boardKeys"][0] for h in inf["held"]], ["AGENT-337", "AGENT-612", "AGENT-759"])
            self.assertEqual(inf["held"][0]["title"], "Reliable CI runners on Gitea and homelab")
            self.assertEqual(inf["held"][1]["title"], "Offsite backup copy for T3 history")
            self.assertEqual(inf["held"][2]["title"], "Set-up script test no longer flakes")
            self.assertTrue(inf["held"][0]["alsoRunning"])
            self.assertIn("codex over pace", inf["held"][0]["frees"])
            # Resting bucket has AGENT-95 and AGENT-404, excludes Done AGENT-999, counts Backlog AGENT-998
            self.assertEqual([r["boardKey"] for r in inf["resting"]], ["AGENT-95", "AGENT-404"])
            self.assertEqual(inf["backlog_resting_count"], 1)

            rendered = "\n".join(fs.format_in_flight_lines(inf, now))
            self.assertIn("## Running now (5)", rendered)
            self.assertIn("last activity 2s ago (17:41Z)", rendered)
            self.assertIn("## Waiting on build, review, or merge (4)", rendered)
            self.assertIn("## Held by allowance check (3)", rendered)
            self.assertIn("## Resting (2)", rendered)
            self.assertIn("waits for count: 24 hours of alerts, until 2026-12-29", rendered)
            self.assertIn("(+1 deferred Backlog items with board wait dates omitted)", rendered)
            self.assertNotIn("watchdog", rendered.lower())
            self.assertNotIn("AGENT-800", rendered)
            self.assertNotIn("AGENT-801", rendered)

    def test_result_endings_cover_all_four_outcomes_and_invalidate_memo(self):
        now = datetime.datetime(2026, 12, 29, 1, 0, 0, tzinfo=datetime.timezone.utc)
        in_flight = {
            "running": [{"boardKeys": ["AGENT-337"], "actors": ["lead"], "lastActivityAt": "2026-12-29T00:59:50Z"}],
            "waiting": [{"boardKeys": ["AGENT-757"], "reasons": ["waiting on build/checks for dotfiles#3070"]}],
            "held": [{"boardKeys": ["AGENT-715"], "plan": "codex", "frees": "codex over pace (72% left); frees when pace drops below limit or resets"}],
        }
        needs = [
            {"n": 5, "runId": "ae59883863bc6dea", "board_keys": ["AGENT-768"]},
            {"n": 6, "runId": "bb11223344556677", "board_keys": ["AGENT-768"], "folds": ["cc22334455667788"]},
            {"n": 17, "runId": "d972bde54ea6e04e", "board_keys": []},
        ]
        handoffs = {
            "AGENT-425": {"handoff": "Waits for: answer, until card d972bde54ea6e04e", "lead": ""},
            "AGENT-404": {"handoff": "Waits for: count: 24h alerts, until 2026-12-29", "lead": "lead-404"},
            "AGENT-770": {"handoff": "Given to: lead-770", "lead": "lead-770"},
            "AGENT-771": {"handoff": "", "lead": ""},
        }
        plane_items = {
            "AGENT-768": {"name": "Audit of decisions", "state_name": "In Progress"},
            "AGENT-425": {"name": "Sure trial", "state_name": "In Progress"},
            "AGENT-337": {"name": "Reliable CI", "state_name": "In Progress"},
            "AGENT-757": {"name": "Restart reminder", "state_name": "In Progress"},
            "AGENT-715": {"name": "Mac mini", "state_name": "In Progress"},
            "AGENT-404": {"name": "Stewards", "state_name": "In Progress"},
            "AGENT-770": {"name": "Search refresh", "state_name": "In Progress"},
            "AGENT-771": {"name": "Orphan open item", "state_name": "In Progress"},
            "AGENT-555": {"name": "Context7 removed", "state_name": "Done"},
        }
        db = {
            "threads": [{"threadId": "lead-404", "title": "Stewards lead"}, {"threadId": "lead-770", "title": "Search lead"}],
            "running_threads": [],
            "unsettled_thread_meta": {},
        }
        resolve = fs.build_ending_resolver(needs=needs, in_flight=in_flight, handoffs=handoffs, plane_items=plane_items, db=db, now=now)

        # 1. Decision for him (direct board_keys match + handoff `until card` match)
        d1, fp1 = resolve(["AGENT-768"])
        self.assertEqual(d1, "decision for him — card #5 (ae598838)")
        self.assertEqual(fp1, "decision:5:ae59883863bc6dea")
        d2, fp2 = resolve(["AGENT-425"])
        self.assertEqual(d2, "decision for him — card #17 (d972bde5)")
        self.assertEqual(fp2, "decision:17:d972bde54ea6e04e")

        # 2. Next step (running, waiting, held, resting with lead, assigned idle)
        r_disp, r_fp = resolve(["AGENT-337"])
        self.assertIn("next step (AGENT-337): lead running, last activity 10s ago (00:59Z)", r_disp)
        self.assertEqual(r_fp, "running:AGENT-337:lead")
        w_disp, _ = resolve(["AGENT-757"])
        self.assertEqual(w_disp, "next step (AGENT-757): waiting on build/checks for dotfiles#3070")
        h_disp, _ = resolve(["AGENT-715"])
        self.assertIn("next step (AGENT-715): held by allowance check (codex over pace", h_disp)
        rest_disp, _ = resolve(["AGENT-404"])
        self.assertEqual(rest_disp, "next step (AGENT-404): Stewards lead, waits for count: 24h alerts, until 2026-12-29")
        idle_disp, _ = resolve(["AGENT-770"])
        self.assertEqual(idle_disp, "next step (AGENT-770): assigned to Search lead (idle)")

        # 3. Finished, nothing follows
        fin_disp, fin_fp = resolve(["AGENT-555"])
        self.assertEqual((fin_disp, fin_fp), ("finished, nothing follows", "finished"))

        # 4. Open/folded card named in text beats board-key fallback and works with no board key;
        #    no board item + no open card -> "no board item"; open board item with no owner/wait/card -> "nobody is following this up"
        self.assertEqual(
            resolve([], text="The first repair has its card: ae59883863bc6dea."),
            ("decision for him — card #5 (ae598838)", "decision:5:ae59883863bc6dea"),
        )
        self.assertEqual(
            resolve(["AGENT-768"], text="AGENT-768 notice for second card bb11223344556677."),
            ("decision for him — card #6 (bb112233)", "decision:6:bb11223344556677"),
        )
        self.assertEqual(
            resolve([], text="Notice for folded card cc22334455667788."),
            ("decision for him — card #6 (bb112233)", "decision:6:bb11223344556677"),
        )
        self.assertEqual(resolve([], text="The closed card is 0000000011111111."), ("no board item", "no-board-item"))
        self.assertEqual(resolve([]), ("no board item", "no-board-item"))
        self.assertEqual(resolve(["AGENT-771"]), ("nobody is following this up", "nobody"))

        # Verify memo fingerprint changes when ending changes (e.g. AGENT-337 moves from running -> Done)
        plane_done = dict(plane_items, **{"AGENT-337": {"name": "Reliable CI", "state_name": "Done"}})
        resolve_done = fs.build_ending_resolver(needs=needs, in_flight={"running": [], "waiting": [], "held": []}, handoffs=handoffs, plane_items=plane_done, db=db, now=now)
        self.assertNotEqual(r_fp, resolve_done(["AGENT-337"])[1])
        self.assertEqual(resolve_done(["AGENT-337"])[0], "finished, nothing follows")

        # 1-astra-1 & 1-neon-1: consolidate_unread_lines prints per-item Ending: for newest AND older unread results
        # (no cross-item leakage), prints Ending: on [CACHED] hits, and invalidates memo when ONLY the ending changes!
        import item_context as ic
        u_items = [
            {
                "id": "m-901", "status": "unread", "in_backlog": False, "subject": "CI", "kind": "answer",
                "title": "CI newer update (AGENT-337)", "request": "Status?", "result": "Still running.",
                "updated_at": "2026-12-29T00:55:00Z",
            },
            {
                "id": "m-900", "status": "unread", "in_backlog": False, "subject": "CI", "kind": "answer",
                "title": "CI older audit (AGENT-337, AGENT-768)", "request": "Audit?", "result": "Needs card.",
                "updated_at": "2026-12-29T00:10:00Z",
            },
        ]
        bundle = {
            "unread_items": u_items,
            "unread_by_id": {it["id"]: it for it in u_items},
            "board_contexts": {"AGENT-337": {"key": "AGENT-337", "title": "Reliable CI", "asks": []}},
            "contexts_for": lambda ks: [{"key": k, "title": plane_items[k]["name"], "asks": []} for k in ks if k in plane_items],
            "links_map": {}, "pr_keys": {}, "t3_messages": {}, "next_asst_by_msg": {}, "looked_up_mids": set(),
            "plane_error": None, "plane_global_error": None, "related_state_by_key": {},
        }
        raw_lines = [
            "1. [m-901] CI newer update (AGENT-337)",
            "2. [m-900] CI older audit (AGENT-337, AGENT-768)",
        ]
        out1, _, _, st1 = ic.consolidate_unread_lines(raw_lines, bundle, memo_store={"version": 1, "entries": {}}, use_memo=True, ending_for=resolve)
        txt1 = "\n".join(out1)
        # Newest item (m-901, AGENT-337 only) gets running ending — NOT AGENT-768's decision card!
        self.assertIn("Ending: next step (AGENT-337): lead running, last activity 10s ago (00:59Z)", txt1)
        # Older item (m-900, AGENT-337 + AGENT-768) gets its own Ending: with AGENT-768's decision card!
        self.assertIn("— Ending: decision for him — card #5 (ae598838)", txt1)
        self.assertEqual(st1["misses"], 1)

        # Extract memo tag and verify [CACHED] hit prints Ending:, then changing ONLY the ending busts the cache!
        m_tag = re.search(r"=== (unread:AGENT-337)@([0-9a-f]+) ===", txt1)
        self.assertIsNotNone(m_tag)
        memo_store = {"version": 1, "entries": {m_tag.group(1): {"hash": m_tag.group(2), "text": "Saved CI summary on 29 Dec."}}}
        out_hit, _, _, st_hit = ic.consolidate_unread_lines(raw_lines, bundle, memo_store=memo_store, use_memo=True, ending_for=resolve)
        txt_hit = "\n".join(out_hit)
        self.assertEqual(st_hit["hits"], 1)
        self.assertIn("[CACHED — unchanged, paste verbatim", txt_hit)
        self.assertIn("Ending: next step (AGENT-337): lead running", txt_hit)
        self.assertIn("Ending (#2 [m-900]): decision for him — card #5 (ae598838)", txt_hit)

        # Change ONLY the ending (AGENT-337 moves from running -> Done, nothing else in bundle changes) -> cache miss!
        out_bust, _, _, st_bust = ic.consolidate_unread_lines(raw_lines, bundle, memo_store=memo_store, use_memo=True, ending_for=resolve_done)
        self.assertEqual((st_bust["hits"], st_bust["misses"]), (0, 1))
        self.assertIn("Ending: finished, nothing follows", "\n".join(out_bust))



if __name__ == "__main__":
    unittest.main()
