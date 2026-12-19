import importlib.util
import io
import json
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import unittest
from unittest import mock
from contextlib import closing, redirect_stderr, redirect_stdout

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SPEC = importlib.util.spec_from_file_location("quiet_bench", os.path.join(ROOT, "scripts", "quiet-bench.py"))
qb = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(qb)
GOLD = os.path.join(ROOT, "dot_local/share/agent-harness/agent_check/gold/quiet-threads.jsonl")
STEWARDS = os.path.join(ROOT, "dot_local/share/agent-harness/workflow_clients/watchdog-scan.ts")
SECRET = "SECRET-BODY-TEXT-9931"
# The 15 threads the question wording was tuned on (design section 5); no gold row may be one of them.
TUNING_TITLES = {
    "Reflect on Coordinator and Agent Kit", "Review PR 1545 round 2 (Neon)", "Review PR 1545 round 2 (Opus)", "Review PR 1545 round 1 (Neon)", "Review PR 1545 round 1 (Opus)",
    "Homelab follow-ups", "Upgrade agent-host T3 to 0.1.15-nightly", "QMD: why it's slow, and is local semantic search still worth it", "Inventory work paused before the coordination refactor",
    "Vouch: check project at launch", "Audit qmd usage and utility", "Check Workflow and Kit Readiness", "Watchdog every 10 minutes", "Rename change.ts intent steps to plan steps",
    "Plane reconciliation: stale and orphaned work items",
}
T923 = "mcp:dd2f238c-0cd4-4c81-a644-5f76a24d4ef8"
CUT = "2026-01-01T12:00:00.000Z"


def pr(number, linked, state, merged=None, closed=None):
    snap = {"state": state}
    if merged:
        snap["mergedAt"] = merged
    if closed:
        snap["closedAt"] = closed
    return {"repository": "o/r", "number": number, "linkedAt": linked, "snapshot": snap}


def make_db(path):
    with closing(sqlite3.connect(path)) as con:
        con.execute("CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT, updated_at TEXT, archived_at TEXT, deleted_at TEXT, payload_json TEXT)")
        con.execute("CREATE TABLE orchestration_v2_projection_runs (thread_id TEXT, run_id TEXT, status TEXT, requested_at TEXT, completed_at TEXT)")
        con.execute("CREATE TABLE orchestration_v2_projection_messages (thread_id TEXT, message_id TEXT, role TEXT, streaming INTEGER, created_at TEXT, payload_json TEXT)")
        payload = {
            "settledAt": "2026-01-02T10:00:00.000Z", "pinnedAt": "2026-01-01T08:00:00.000Z", "snoozedUntil": None,
            "pullRequests": [
                pr(1, "2026-01-01T09:00:00.000Z", "merged", merged="2026-01-02T09:00:00.000Z", closed="2026-01-02T09:00:00.000Z"),  # merged after the cut-off: was open
                pr(2, "2026-01-01T09:00:00.000Z", "merged", merged="2026-01-01T10:00:00.000Z", closed="2026-01-01T10:00:00.000Z"),  # merged before it: stays merged
                pr(3, "2026-01-02T09:00:00.000Z", "open"),  # linked after it: was not there
            ],
        }
        con.execute("INSERT INTO orchestration_v2_projection_threads VALUES ('t1', '2026-01-03T00:00:00.000Z', '2026-01-04T00:00:00.000Z', NULL, ?)", (json.dumps(payload),))
        con.execute("INSERT INTO orchestration_v2_projection_threads VALUES ('t2', '2026-01-01T00:00:00.000Z', NULL, NULL, '{}')")
        con.execute("INSERT INTO orchestration_v2_projection_runs VALUES ('t1', 'r1', 'completed', '2026-01-01T10:00:00.000Z', '2026-01-01T10:07:00.000Z')")
        con.execute("INSERT INTO orchestration_v2_projection_runs VALUES ('t1', 'r2', 'completed', '2026-01-01T11:00:00.000Z', '2026-01-01T13:00:00.000Z')")  # still open at the cut-off
        con.execute("INSERT INTO orchestration_v2_projection_runs VALUES ('t1', 'r3', 'completed', '2026-01-02T11:00:00.000Z', '2026-01-02T11:30:00.000Z')")  # started later
        con.execute("INSERT INTO orchestration_v2_projection_runs VALUES ('t2', 'r9', 'completed', '2026-01-01T10:00:00.000Z', '2026-01-01T10:07:00.000Z')")
        for i, (role, by, ts) in enumerate([("user", "user", "2026-01-01T10:00:00.000Z"), ("assistant", None, "2026-01-01T10:05:00.000Z"), ("user", "agent", "2026-01-01T10:06:00.000Z")]):
            con.execute("INSERT INTO orchestration_v2_projection_messages VALUES ('t1', ?, ?, 0, ?, ?)", (f"m%{i}:x", role, ts, json.dumps({"text": f"{SECRET} {i}", "createdBy": by})))
        # a notification newer than the last real message, and one after the cut-off: neither moves the quiet clock
        con.execute("INSERT INTO orchestration_v2_projection_messages VALUES ('t1', 'note', 'user', 0, '2026-01-01T11:30:00.000Z', ?)", (json.dumps({"text": "Background task completed.", "notification": {"source": {"kind": "monitor"}}}),))
        con.execute("INSERT INTO orchestration_v2_projection_messages VALUES ('t1', 'late', 'assistant', 0, '2026-01-03T10:00:00.000Z', ?)", (json.dumps({"text": "after the cut-off"}),))
        con.execute("INSERT INTO orchestration_v2_projection_messages VALUES ('t2', 'other', 'assistant', 0, '2026-01-01T10:00:00.000Z', ?)", (json.dumps({"text": "another thread"}),))
        con.commit()


class QuietBenchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.log = os.path.join(self.tmp, "bench.jsonl")
        os.environ["QUIET_BENCH_LOG"] = self.log
        self.addCleanup(os.environ.pop, "QUIET_BENCH_LOG", None)
        qb.LOG_EXTRA.clear()
        self.db = os.path.join(self.tmp, "t3.sqlite")
        make_db(self.db)

    def ro(self, path=None):
        con = qb.open_ro(path or self.db)
        self.addCleanup(con.close)
        return con

    def run_main(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = qb.main(argv)
        return code, out.getvalue(), err.getvalue()

    def rows(self):
        with open(self.log, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh]

    def replay(self, before=CUT):
        out = os.path.join(self.tmp, "scratch.sqlite")
        code, stdout, _ = self.run_main(["replay-db", "t1", "--before", before, "--out", out, "--db", self.db])
        self.assertEqual(code, 0)
        return out, stdout

    def write_gold(self, rows, name="g.jsonl"):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as fh:
            for r in rows:
                fh.write(json.dumps(r) + "\n")
        return path

    def fake_agent_check(self):
        """A stand-in `agent-check`: records how many threads each call got, and answers a verdict for each."""
        script = os.path.join(self.tmp, "fake-agent-check")
        calls = os.path.join(self.tmp, "calls.txt")
        with open(script, "w", encoding="utf-8") as fh:
            fh.write("#!/usr/bin/env python3\nimport json, sys\nd = json.load(sys.stdin)\n"
                     f"open({calls!r}, 'a').write(str(len(d['threads'])) + '\\n')\n"
                     f"print(json.dumps({{'verdicts': [{{'threadId': t['threadId'], 'messageId': t['messageId'], 'step': t['step'], 'verdict': 'done'}} for t in d['threads']], 'errors': []}}))\n")
        os.chmod(script, os.stat(script).st_mode | stat.S_IXUSR)
        return script, calls

    # ---- the gold file ----

    def test_gold_file_follows_the_test_set_rules(self):
        rows = qb.read_jsonl(GOLD)
        self.assertGreaterEqual(len(rows), 40)
        for v in qb.VERDICTS:
            self.assertGreaterEqual(sum(1 for r in rows if r["verdict"] == v), 3, v)
        ids = [r["thread_id"] for r in rows]
        self.assertEqual(len(ids), len(set(ids)), "a thread appears twice")
        for r in rows:
            self.assertEqual(set(r) - {"thread_id", "message_id", "title", "day", "verdict", "held_out", "note", "facts"}, set(), "a gold row holds ids, a label and facts, never message text")
            self.assertIn(r["verdict"], qb.VERDICTS)
            self.assertIsInstance(r["held_out"], bool)
            self.assertLessEqual(len(r.get("note", "")), 200)
            self.assertNotIn(r["title"], TUNING_TITLES)
            self.assertTrue(qb.THREAD_ID_RE.match(r["thread_id"]), r["thread_id"])
        for r in rows:
            self.assertRegex(r["day"], r"^\d{4}-\d\d-\d\d$")
            if r["thread_id"] != T923:
                self.assertTrue(r["held_out"], r["title"])
                self.assertLess(r["day"], "2026-12-07", "a held-out row is from a day before the tuning days")
        row923 = [r for r in rows if r["thread_id"] == T923]
        self.assertEqual([(r["held_out"], r["verdict"], r["day"]) for r in row923], [(False, "handoff", "2026-12-08")])

    def test_gold_rows_carry_the_wire_facts_and_a_valid_step(self):
        for r in qb.read_jsonl(GOLD):
            f = r["facts"]
            self.assertIn(f["step"], (60, 120, 240, 720, 1440), r["title"])
            self.assertGreaterEqual(f["quietMinutes"], f["step"])
            for p in f["openPrs"]:
                self.assertEqual(set(p), {"repo", "number", "watched"})

    # ---- reading texts as of a message ----

    def test_messages_as_of_stops_at_the_message_and_text_is_by_rowid(self):
        con = self.ro()
        msgs = qb.messages_as_of(con, "t1", "m%1:x")
        self.assertEqual([m[1] for m in msgs], ["m%1:x", "m%0:x"])
        self.assertIsNone(qb.messages_as_of(con, "t1", "nope"))
        self.assertIsNone(qb.messages_as_of(con, "t1", "note"), "a notification is not a real message")
        self.assertIsNone(qb.messages_as_of(con, "t1; DROP", "m%1:x"))
        self.assertTrue(qb.text_of(con, msgs[0][0]).startswith(SECRET))

    def test_messages_as_of_reaches_a_message_far_behind_the_newest_fifty(self):
        with closing(sqlite3.connect(self.db)) as con:
            for i in range(60):
                con.execute("INSERT INTO orchestration_v2_projection_messages VALUES ('t1', ?, 'assistant', 0, ?, ?)", (f"later{i:02d}", f"2026-02-01T10:{i:02d}:00.000Z", json.dumps({"text": "later"})))
            con.commit()
        msgs = qb.messages_as_of(self.ro(), "t1", "m%1:x")
        self.assertEqual([m[1] for m in msgs], ["m%1:x", "m%0:x"], "a row anchored deep in a long thread is still readable, and nothing newer than it is")

    def test_thread_payload_authors(self):
        con = self.ro()
        p = qb.thread_payload(con, {"thread_id": "t1", "message_id": "m%2:x", "title": "T"})
        self.assertEqual((p["lastMessageFrom"], p["inboundFrom"]), ("other-agent", "other-agent"))
        p = qb.thread_payload(con, {"thread_id": "t1", "message_id": "m%1:x", "title": "T"})
        self.assertEqual((p["lastMessageFrom"], p["inboundFrom"]), ("agent", "owner"))

    def test_the_database_is_opened_read_only(self):
        con = self.ro()
        with self.assertRaises(sqlite3.OperationalError):
            con.execute("DELETE FROM orchestration_v2_projection_messages")

    # ---- gold ----

    def test_gold_with_no_rows_fails_with_a_row(self):
        empty = os.path.join(self.tmp, "empty.jsonl")
        open(empty, "w").close()
        code, _, _ = self.run_main(["gold", "--gold", empty, "--db", self.db])
        self.assertEqual((code, self.rows()[-1]["outcome"]), (2, "failed"))

    def test_gold_counts_a_failed_batch_as_no_verdict_and_prints_no_text(self):
        gold = self.write_gold([{"thread_id": "t1", "message_id": "m%1:x", "title": "T", "verdict": "done", "held_out": True, "note": "n"}])
        code, stdout, _ = self.run_main(["gold", "--gold", gold, "--db", self.db, "--agent-check", "/bin/false"])
        self.assertEqual(code, 0)
        self.assertIn("held-out accuracy: 0/1", stdout)
        self.assertEqual(self.rows()[-1]["no_verdict"], 1)
        with open(self.log, encoding="utf-8") as fh:
            self.assertNotIn(SECRET, stdout + fh.read())

    def test_gold_batches_at_twenty_prints_a_matrix_and_leaves_the_not_held_out_row_out_of_accuracy(self):
        row = {"thread_id": "t1", "message_id": "m%1:x", "title": "T", "verdict": "done", "held_out": True, "note": "n"}
        rows = [dict(row) for _ in range(44)] + [dict(row, held_out=False, verdict="handoff")]  # the handoff row is judged `done`: wrong, but not held out
        fake, calls = self.fake_agent_check()
        code, stdout, _ = self.run_main(["gold", "--gold", self.write_gold(rows), "--db", self.db, "--agent-check", fake])
        self.assertEqual(code, 0)
        with open(calls, encoding="utf-8") as fh:
            self.assertEqual([int(x) for x in fh.read().split()], [20, 20, 5])
        self.assertIn("held-out accuracy: 44/44 = 100.0%", stdout)
        self.assertIn("handoff: precision 0/0 recall 0/1", stdout)
        self.assertIn("expected \\ judged", stdout)
        self.assertEqual((self.rows()[-1]["batches"], self.rows()[-1]["rows"], self.rows()[-1]["held_out"]), (3, 45, 44))

    def test_gold_counts_a_row_it_cannot_read_as_no_verdict(self):
        gold = self.write_gold([{"thread_id": "t1", "message_id": "gone", "title": "T", "verdict": "done", "held_out": True, "note": "n"}])
        fake, calls = self.fake_agent_check()
        code, stdout, _ = self.run_main(["gold", "--gold", gold, "--db", self.db, "--agent-check", fake])
        self.assertEqual(code, 0)
        self.assertIn("held-out accuracy: 0/1", stdout)
        self.assertEqual((self.rows()[-1]["unreadable"], self.rows()[-1]["no_verdict"]), (1, 1))
        self.assertFalse(os.path.exists(calls), "nothing readable, so the command is not called")

    # ---- replay-db ----

    def test_replay_db_cuts_clears_marks_and_ages_the_last_message(self):
        out, stdout = self.replay()
        self.assertIn("about 65 minutes old", stdout)
        with closing(sqlite3.connect(out)) as con:
            ids = [r[0] for r in con.execute("SELECT message_id FROM orchestration_v2_projection_messages ORDER BY created_at")]
            self.assertEqual(ids, ["m%0:x", "m%1:x", "m%2:x", "note"], "the cut-off drops the later message and the other thread's rows")
            t = con.execute("SELECT thread_id, updated_at, archived_at, payload_json FROM orchestration_v2_projection_threads").fetchall()
            self.assertEqual([x[0] for x in t], ["t1"])
            self.assertIsNone(t[0][2], "archived after the cut-off: cleared")
            p = json.loads(t[0][3])
            self.assertIsNone(p["settledAt"], "settled after the cut-off: cleared")
            self.assertIsNotNone(p["pinnedAt"], "pinned before the cut-off: kept")
            last = max(con.execute("SELECT created_at FROM orchestration_v2_projection_messages WHERE message_id <> 'note'"))[0]
            age = (qb.datetime.datetime.now(qb.datetime.timezone.utc) - qb.parse_utc(last)).total_seconds() / 60
            self.assertAlmostEqual(age, 65, delta=2, msg="the last REAL message (not the notification) is about 65 minutes old")
        self.assertFalse(SECRET in stdout)
        row = self.rows()[-1]
        self.assertEqual((row["cmd"], row["outcome"], row["exit"]), ("replay-db", "ok", 0))

    def test_replay_db_applies_the_cutoff_to_runs(self):
        out, _ = self.replay()
        with closing(sqlite3.connect(out)) as con:
            runs = {r[0]: (r[1], r[2]) for r in con.execute("SELECT run_id, status, completed_at FROM orchestration_v2_projection_runs")}
        self.assertEqual(sorted(runs), ["r1", "r2"], "a run that started after the cut-off is not copied")
        self.assertEqual(runs["r2"], ("running", None), "a run that ended after the cut-off was still open at it")
        self.assertEqual(runs["r1"][0], "completed")

    def test_replay_db_restores_a_pr_that_merged_after_the_cutoff_and_drops_one_linked_after_it(self):
        out, _ = self.replay()
        with closing(sqlite3.connect(out)) as con:
            prs = json.loads(con.execute("SELECT payload_json FROM orchestration_v2_projection_threads").fetchone()[0])["pullRequests"]
        by = {p["number"]: p["snapshot"] for p in prs}
        self.assertEqual(sorted(by), [1, 2])
        self.assertEqual(by[1], {"state": "open"})
        self.assertEqual(by[2]["state"], "merged")

    def test_replay_db_builds_every_table_the_watchdog_scan_reads(self):
        with open(STEWARDS, encoding="utf-8") as fh:
            wanted = set(re.findall(r"\b(orchestration_v2_projection_\w+|scheduled_tasks)\b", fh.read()))
        self.assertTrue(wanted)
        self.assertEqual(wanted - set(qb.TABLES), set(), "a table the scan reads that quiet-bench replay-db does not copy")

    def test_replay_db_leaves_the_source_unchanged_and_readable_read_only(self):
        with open(self.db, "rb") as fh:
            before = fh.read()
        self.replay()
        with open(self.db, "rb") as fh:
            self.assertEqual(fh.read(), before)

    def test_replay_db_rejects_a_bad_thread_id_and_a_thread_with_no_messages(self):
        out = os.path.join(self.tmp, "scratch.sqlite")
        code, _, _ = self.run_main(["replay-db", "t1;x", "--before", CUT, "--out", out, "--db", self.db])
        self.assertEqual(code, 2)
        self.assertEqual(self.rows()[-1]["outcome"], "usage")
        code, _, _ = self.run_main(["replay-db", "t1", "--before", "2025-01-01T00:00:00.000Z", "--out", out, "--db", self.db])
        self.assertEqual((code, self.rows()[-1]["outcome"]), (2, "failed"))

    def test_shift_iso_handles_any_number_of_fraction_digits(self):
        d = qb.datetime.timedelta(hours=1)
        self.assertEqual(qb.shift_iso("2026-12-08T03:42:27.6486962Z", d), "2026-12-08T04:42:27.648Z")
        self.assertEqual(qb.shift_iso("a 2026-12-08T03:42:27Z b", d), "a 2026-12-08T04:42:27.000Z b")

    def test_replay_db_overwrites_an_existing_scratch_file(self):
        out, _ = self.replay()
        out2, _ = self.replay()
        self.assertEqual(out, out2)
        with closing(sqlite3.connect(out)) as con:
            self.assertEqual(con.execute("SELECT count(*) FROM orchestration_v2_projection_threads").fetchone()[0], 1)

    def test_replay_db_never_replaces_the_source_database(self):
        with open(self.db, "rb") as fh:
            before = fh.read()
        for out in (self.db, os.path.join(self.tmp, ".", os.path.basename(self.db))):
            code, _, err = self.run_main(["replay-db", "t1", "--before", CUT, "--out", out, "--db", self.db])
            self.assertEqual(code, 2)
            self.assertIn("refusing", err)
            self.assertEqual(self.rows()[-1]["outcome"], "usage")
        link = os.path.join(self.tmp, "link.sqlite")
        os.symlink(self.db, link)
        code, _, _ = self.run_main(["replay-db", "t1", "--before", CUT, "--out", link, "--db", self.db])
        self.assertEqual(code, 2)
        hard = os.path.join(self.tmp, "hard.sqlite")  # another name for the same file: a different path, so only samefile sees it
        os.link(self.db, hard)
        code, _, err = self.run_main(["replay-db", "t1", "--before", CUT, "--out", hard, "--db", self.db])
        self.assertEqual((code, "same file" in err), (2, True))
        with open(self.db, "rb") as fh:
            self.assertEqual(fh.read(), before)
        self.assertTrue(os.path.exists(link) and os.path.exists(hard))

    def test_replay_db_will_not_delete_an_existing_file_outside_the_temp_dir(self):
        elsewhere = tempfile.mkdtemp()  # stands in for the temp dir; self.tmp is then "outside" it
        self.addCleanup(shutil.rmtree, elsewhere, True)
        keep = os.path.join(self.tmp, "precious.sqlite")
        with open(keep, "w") as fh:
            fh.write("not yours")
        with mock.patch.object(qb.tempfile, "gettempdir", return_value=elsewhere):
            code, _, err = self.run_main(["replay-db", "t1", "--before", CUT, "--out", keep, "--db", self.db])
        self.assertEqual(code, 2)
        self.assertIn("outside the temp dir", err)
        with open(keep) as fh:
            self.assertEqual(fh.read(), "not yours")

    def test_one_call_does_not_leak_its_counts_into_the_next_row(self):
        self.run_main(["replay-db", "t1", "--before", CUT, "--out", os.path.join(self.tmp, "a.sqlite"), "--db", self.db])
        self.run_main(["report"])
        self.assertNotIn("tables", self.rows()[-1])

    def test_small_helpers_reject_what_is_not_theirs(self):
        self.assertEqual(qb.author("system", None), "unknown")
        self.assertEqual(qb.author("user", "weird"), "unknown")
        self.assertIsNone(qb.parse_utc("not a time"))
        self.assertIsNone(qb.parse_utc(None))
        self.assertFalse(qb.is_real_message({"streaming": 1, "payload_json": json.dumps({"text": "x"})}))
        self.assertFalse(qb.is_real_message({"streaming": 0, "payload_json": "not json"}))
        self.assertFalse(qb.is_real_message({"streaming": 0, "payload_json": json.dumps({"text": ""})}))
        self.assertTrue(qb.is_real_message({"streaming": 0, "payload_json": json.dumps({"text": "x"})}))

    def test_the_script_runs_as_a_program_and_exits_with_the_code(self):
        import subprocess
        import sys
        env = dict(os.environ, QUIET_BENCH_LOG=self.log, WORKFLOWS_LOG=os.path.join(self.tmp, "none-wf.jsonl"), AGENT_CHECK_LOG=os.path.join(self.tmp, "none-ac.jsonl"))
        ok = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "scripts", "quiet-bench.py"), "report"], env=env, capture_output=True, text=True)
        self.assertEqual(ok.returncode, 0)
        bad = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "scripts", "quiet-bench.py"), "nonsense"], env=env, capture_output=True, text=True)
        self.assertEqual(bad.returncode, 2)
        self.assertEqual([r["outcome"] for r in self.rows()], ["ok", "usage"])

    # ---- errors and the log ----

    def test_usage_error_and_runtime_error_each_write_a_row(self):
        code, _, _ = self.run_main(["nonsense"])
        self.assertEqual((code, self.rows()[-1]["outcome"]), (2, "usage"))
        code, _, _ = self.run_main(["replay-db", "t1", "--before", CUT, "--out", os.path.join(self.tmp, "x.sqlite"), "--db", os.path.join(self.tmp, "no-such.sqlite")])
        self.assertEqual((code, self.rows()[-1]["outcome"]), (1, "error"))
        code, _, _ = self.run_main(["replay-db"])
        self.assertEqual((code, self.rows()[-1]["outcome"]), (2, "usage"))

    def test_an_unwritable_log_never_changes_the_result(self):
        os.environ["QUIET_BENCH_LOG"] = "/proc/nope/bench.jsonl"
        code, _, _ = self.run_main(["report"])
        self.assertEqual(code, 0)

    # ---- report ----

    def report(self, wf_rows, ac_rows=(), argv=("report",)):
        wf, ac = os.path.join(self.tmp, "wf.jsonl"), os.path.join(self.tmp, "ac.jsonl")
        for path, rows in ((wf, wf_rows), (ac, ac_rows)):
            with open(path, "w", encoding="utf-8") as fh:
                for r in rows:
                    fh.write(json.dumps(r) + "\n")
        os.environ["WORKFLOWS_LOG"], os.environ["AGENT_CHECK_LOG"] = wf, ac
        try:
            return self.run_main(list(argv))
        finally:
            del os.environ["WORKFLOWS_LOG"], os.environ["AGENT_CHECK_LOG"]

    @staticmethod
    def judged(utc, thread="t1", msg="m1", step=60, verdict="handoff"):
        return {"utc": utc, "action": "watchdog-quiet", "outcome": "judged", "notice": "sent", "threads": [{"threadId": thread, "msgId": msg, "step": step, "verdict": verdict}]}

    @staticmethod
    def left(utc, thread="t1", msg="m1", reason="new-message"):
        return {"utc": utc, "action": "watchdog-quiet", "outcome": "left", "threadId": thread, "msgId": msg, "reason": reason}

    def test_report_counts_from_the_logs_and_prints_no_text(self):
        code, stdout, _ = self.report([
            {"action": "watchdog-scan", "quietThreads": 3, "quietToJudge": 1},
            self.judged("2026-12-08T10:00:00.000Z"), self.left("2026-12-08T10:20:00.000Z"),
        ], [{"action": "quiet", "outcome": "ok", "cost_usd": 0.001}], ("report", "--thread", "t1"))
        self.assertEqual(code, 0)
        self.assertIn("'handoff': 1", stdout)
        self.assertIn("answered by a new message within the hour: 1", stdout)
        self.assertIn("thread t1: 2 watchdog-quiet rows", stdout)

    def test_report_measure_five_needs_the_same_message_in_the_hour_after_the_handoff(self):
        for name, rows, want in [
            ("inside the hour", [self.judged("2026-12-08T10:00:00.000Z"), self.left("2026-12-08T10:59:00.000Z")], 1),
            ("after the hour", [self.judged("2026-12-08T10:00:00.000Z"), self.left("2026-12-08T11:01:00.000Z")], 0),
            ("before the handoff", [self.left("2026-12-08T09:50:00.000Z"), self.judged("2026-12-08T10:00:00.000Z")], 0),
            ("another message", [self.judged("2026-12-08T10:00:00.000Z"), self.left("2026-12-08T10:10:00.000Z", msg="m2")], 0),
            ("another thread", [self.judged("2026-12-08T10:00:00.000Z"), self.left("2026-12-08T10:10:00.000Z", thread="t2")], 0),
            ("settled, not a new message", [self.judged("2026-12-08T10:00:00.000Z"), self.left("2026-12-08T10:10:00.000Z", reason="settled")], 0),
            ("a later step is not the first", [self.judged("2026-12-08T10:00:00.000Z"), self.judged("2026-12-08T12:00:00.000Z", step=120), self.left("2026-12-08T12:10:00.000Z")], 0),
        ]:
            _, stdout, _ = self.report(rows)
            self.assertIn(f"answered by a new message within the hour: {want}", stdout, name)

    def test_report_shows_error_rows_per_thread(self):
        _, stdout, _ = self.report([], [{"action": "quiet", "outcome": "error", "session": "t1"}, {"action": "quiet", "outcome": "error", "session": "t1"}, {"action": "quiet", "outcome": "done", "session": "t2"}])
        self.assertIn("errors: 2", stdout)
        self.assertIn("worst thread error rows: 2", stdout)

    def test_no_log_row_holds_message_text(self):
        gold = self.write_gold([{"thread_id": "t1", "message_id": "m%1:x", "title": "T", "verdict": "done", "held_out": True, "note": "n"}])
        fake, _ = self.fake_agent_check()
        self.run_main(["gold", "--gold", gold, "--db", self.db, "--agent-check", fake])
        self.replay()
        self.report([])
        with open(self.log, encoding="utf-8") as fh:
            text = fh.read()
        self.assertGreaterEqual(len(self.rows()), 3)
        self.assertNotIn(SECRET, text)


if __name__ == "__main__":
    unittest.main()
