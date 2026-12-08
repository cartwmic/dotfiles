import importlib.util
import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SPEC = importlib.util.spec_from_file_location("quiet_bench", os.path.join(ROOT, "scripts", "quiet-bench.py"))
qb = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(qb)
GOLD = os.path.join(ROOT, "dot_local/share/agent-harness/agent_check/gold/quiet-threads.jsonl")
SECRET = "SECRET-BODY-TEXT-9931"


def make_db(path):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT, archived_at TEXT, deleted_at TEXT, payload_json TEXT)")
    con.execute("CREATE TABLE orchestration_v2_projection_runs (thread_id TEXT, status TEXT, requested_at TEXT, completed_at TEXT)")
    con.execute("CREATE TABLE orchestration_v2_projection_messages (thread_id TEXT, message_id TEXT, role TEXT, streaming INTEGER, created_at TEXT, payload_json TEXT)")
    con.execute("INSERT INTO orchestration_v2_projection_threads VALUES ('t1', NULL, NULL, ?)", (json.dumps({"settledAt": "2026-01-02T10:00:00.000Z", "pullRequests": []}),))
    for i, (role, by, ts) in enumerate([("user", "user", "2026-01-01T10:00:00.000Z"), ("assistant", None, "2026-01-01T10:05:00.000Z"), ("user", "agent", "2026-01-01T10:06:00.000Z")]):
        con.execute("INSERT INTO orchestration_v2_projection_messages VALUES ('t1', ?, ?, 0, ?, ?)", (f"m%{i}:x", role, ts, json.dumps({"text": f"{SECRET} {i}", "createdBy": by})))
    con.execute("INSERT INTO orchestration_v2_projection_messages VALUES ('t1', 'late', 'assistant', 0, '2026-01-03T10:00:00.000Z', ?)", (json.dumps({"text": "after the cut-off"}),))
    con.commit()
    con.close()


class QuietBenchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.log = os.path.join(self.tmp, "bench.jsonl")
        os.environ["QUIET_BENCH_LOG"] = self.log
        qb.LOG_EXTRA.clear()
        self.db = os.path.join(self.tmp, "t3.sqlite")
        make_db(self.db)

    def run_main(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = qb.main(argv)
        return code, out.getvalue(), err.getvalue()

    def rows(self):
        with open(self.log) as fh:
            return [json.loads(line) for line in fh]

    def test_gold_file_has_no_text_and_every_verdict(self):
        rows = qb.read_jsonl(GOLD)
        self.assertGreaterEqual(len(rows), 1)
        for r in rows:
            self.assertEqual(set(r) - {"thread_id", "message_id", "title", "verdict", "held_out", "note", "facts"}, set())
            self.assertIn(r["verdict"], qb.VERDICTS)
            self.assertIsInstance(r["held_out"], bool)
            self.assertLessEqual(len(r.get("note", "")), 200)

    def test_messages_as_of_stops_at_the_message_and_text_is_by_rowid(self):
        con = qb.open_ro(self.db)
        msgs = qb.messages_as_of(con, "t1", "m%1:x")
        self.assertEqual([m[1] for m in msgs], ["m%1:x", "m%0:x"])
        self.assertIsNone(qb.messages_as_of(con, "t1", "nope"))
        self.assertIsNone(qb.messages_as_of(con, "t1; DROP", "m%1:x"))
        self.assertTrue(qb.text_of(con, msgs[0][0]).startswith(SECRET))

    def test_thread_payload_authors(self):
        con = qb.open_ro(self.db)
        p = qb.thread_payload(con, {"thread_id": "t1", "message_id": "m%2:x", "title": "T"})
        self.assertEqual((p["lastMessageFrom"], p["inboundFrom"]), ("other-agent", "other-agent"))
        p = qb.thread_payload(con, {"thread_id": "t1", "message_id": "m%1:x", "title": "T"})
        self.assertEqual((p["lastMessageFrom"], p["inboundFrom"]), ("agent", "owner"))

    def test_the_database_is_opened_read_only(self):
        con = qb.open_ro(self.db)
        with self.assertRaises(sqlite3.OperationalError):
            con.execute("DELETE FROM orchestration_v2_projection_messages")

    def test_replay_db_cuts_clears_marks_and_ages_the_last_message(self):
        out = os.path.join(self.tmp, "scratch.sqlite")
        code, stdout, _ = self.run_main(["replay-db", "t1", "--before", "2026-01-01T12:00:00.000Z", "--out", out, "--db", self.db])
        self.assertEqual(code, 0)
        con = sqlite3.connect(out)
        ids = [r[0] for r in con.execute("SELECT message_id FROM orchestration_v2_projection_messages ORDER BY created_at")]
        self.assertEqual(ids, ["m%0:x", "m%1:x", "m%2:x"])
        self.assertFalse(SECRET in stdout)
        row = self.rows()[-1]
        self.assertEqual((row["cmd"], row["outcome"], row["exit"]), ("replay-db", "ok", 0))

    def test_replay_db_clears_a_mark_set_after_the_cutoff(self):
        out = os.path.join(self.tmp, "scratch.sqlite")
        self.run_main(["replay-db", "t1", "--before", "2026-01-01T12:00:00.000Z", "--out", out, "--db", self.db])
        payload = json.loads(sqlite3.connect(out).execute("SELECT payload_json FROM orchestration_v2_projection_threads").fetchone()[0])
        self.assertIsNone(payload["settledAt"])

    def test_replay_db_rejects_a_bad_thread_id_and_a_thread_with_no_messages(self):
        out = os.path.join(self.tmp, "scratch.sqlite")
        code, _, err = self.run_main(["replay-db", "t1;x", "--before", "2026-01-01T12:00:00.000Z", "--out", out, "--db", self.db])
        self.assertEqual(code, 2)
        self.assertEqual(self.rows()[-1]["outcome"], "usage")
        code, _, _ = self.run_main(["replay-db", "t1", "--before", "2025-01-01T00:00:00.000Z", "--out", out, "--db", self.db])
        self.assertEqual((code, self.rows()[-1]["outcome"]), (2, "failed"))

    def test_usage_error_writes_a_row(self):
        code, _, _ = self.run_main(["nonsense"])
        self.assertEqual(code, 2)
        self.assertEqual(self.rows()[-1]["outcome"], "usage")

    def test_gold_with_no_rows_fails_with_a_row(self):
        empty = os.path.join(self.tmp, "empty.jsonl")
        open(empty, "w").close()
        code, _, _ = self.run_main(["gold", "--gold", empty, "--db", self.db])
        self.assertEqual((code, self.rows()[-1]["outcome"]), (2, "failed"))

    def test_gold_counts_a_failed_batch_as_no_verdict(self):
        gold = os.path.join(self.tmp, "g.jsonl")
        with open(gold, "w") as fh:
            fh.write(json.dumps({"thread_id": "t1", "message_id": "m%1:x", "title": "T", "verdict": "done", "held_out": True, "note": "n"}) + "\n")
        code, stdout, _ = self.run_main(["gold", "--gold", gold, "--db", self.db, "--agent-check", "/bin/false"])
        self.assertEqual(code, 0)
        self.assertIn("held-out accuracy: 0/1", stdout)
        self.assertEqual(self.rows()[-1]["no_verdict"], 1)
        self.assertNotIn(SECRET, stdout + open(self.log).read())

    def test_gold_scores_a_verdict_from_the_command(self):
        gold = os.path.join(self.tmp, "g.jsonl")
        with open(gold, "w") as fh:
            fh.write(json.dumps({"thread_id": "t1", "message_id": "m%1:x", "title": "T", "verdict": "done", "held_out": True, "note": "n"}) + "\n")
        fake = os.path.join(self.tmp, "fake-agent-check")
        with open(fake, "w") as fh:
            fh.write("#!/bin/sh\ncat >/dev/null\necho '{\"verdicts\":[{\"threadId\":\"t1\",\"messageId\":\"m%1:x\",\"verdict\":\"done\"}],\"errors\":[]}'\n")
        os.chmod(fake, 0o755)
        code, stdout, _ = self.run_main(["gold", "--gold", gold, "--db", self.db, "--agent-check", fake])
        self.assertIn("held-out accuracy: 1/1", stdout)

    def test_report_counts_from_the_logs_and_prints_no_text(self):
        wf = os.path.join(self.tmp, "wf.jsonl")
        ac = os.path.join(self.tmp, "ac.jsonl")
        with open(wf, "w") as fh:
            fh.write(json.dumps({"action": "watchdog-scan", "quietThreads": 3, "quietToJudge": 1}) + "\n")
            fh.write(json.dumps({"action": "watchdog-quiet", "outcome": "judged", "notice": "sent", "threads": [{"threadId": "t1", "verdict": "handoff", "step": 60}]}) + "\n")
            fh.write(json.dumps({"action": "watchdog-quiet", "outcome": "left", "threadId": "t1", "reason": "new-message"}) + "\n")
        with open(ac, "w") as fh:
            fh.write(json.dumps({"action": "quiet", "outcome": "ok", "cost_usd": 0.001}) + "\n")
        os.environ["WORKFLOWS_LOG"], os.environ["AGENT_CHECK_LOG"] = wf, ac
        try:
            code, stdout, _ = self.run_main(["report", "--thread", "t1"])
        finally:
            del os.environ["WORKFLOWS_LOG"], os.environ["AGENT_CHECK_LOG"]
        self.assertEqual(code, 0)
        self.assertIn("'handoff': 1", stdout)
        self.assertIn("answered by a new message: 1", stdout)

    def test_an_unwritable_log_never_changes_the_result(self):
        os.environ["QUIET_BENCH_LOG"] = "/proc/nope/bench.jsonl"
        code, _, _ = self.run_main(["report"])
        self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
