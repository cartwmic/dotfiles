"""session-cost thread: tokens and list-price cost of one T3 thread, from a fixture T3 database and fixture transcripts.
Run: python3 -m unittest discover -s tests/session-cost

Fixture (list prices from analyze.py RATES, worked by hand):
  T1  claude, native N1, file N1.jsonl:
        msg_A sonnet 10:00  in 1000, out 2000, cache read 10000, cache write 5m 4000  = 2000+20000+1000+10000 = 33000e-6 = $0.033
        msg_B sonnet 10:01  out 1000, advisor iteration (claude-opus-5-5, in 5000, out 1000)  main = 10000e-6 = $0.01; advisor = 20000+20000 = 40000e-6 = $0.04
      N1/subagents/h.jsonl: msg_C haiku 10:02, cache read 1000, out 1000 (short rates .01/.5) = 10+500 = 510e-6 = $0.00051
                            msg_A again 10:05 (same id as in the parent file: counted once, in the parent)
  T2  child of T1, claude, native N2: msg_D sonnet 10:03 in 100 = 200e-6 = $0.0002
  T3  child of T1, no provider row (an Agent-tool helper): adds nothing, does not set `incomplete`
  T4  child of T1, antigravity (delegated): `skipped`, `incomplete`
  G   antigravity, two provider rows: usage null, provider-not-claude, one skipped entry
  P   claude with only a `pending:` native id: nothing to read
  X   claude, native id with no transcript file
  E   no provider row and no descendants: nothing to read
"""
import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SHARE = ROOT / "dot_local/share/token-efficiency"
sys.path.insert(0, str(SHARE))
import collect  # noqa: E402
import session_cost  # noqa: E402


def rec(mid, ts, model="claude-sonnet-5-5", inp=0, out=0, cr=0, cw5m=0, cw1h=0, iterations=None):
    usage = {"input_tokens": inp, "output_tokens": out, "cache_read_input_tokens": cr, "cache_creation_input_tokens": cw5m + cw1h,
             "cache_creation": {"ephemeral_5m_input_tokens": cw5m, "ephemeral_1h_input_tokens": cw1h}}
    if iterations:
        usage["iterations"] = iterations
    return {"type": "assistant", "timestamp": ts, "message": {"id": mid, "model": model, "usage": usage, "content": []}}


def write(path, recs):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in recs))


def thread_payload(parent=None):
    return json.dumps({"lineage": {"parentThreadId": parent}} if parent else {})


def provider(thread, driver, native, n=0):
    return ("pt-%s-%d" % (thread, n), thread, driver, json.dumps({"driver": driver, "nativeThreadRef": {"driver": driver, "nativeId": native}}))


def build_t3(path):
    db = sqlite3.connect(path)
    db.execute("create table orchestration_v2_projection_threads(thread_id text primary key, payload_json text)")
    db.execute("create table orchestration_v2_projection_provider_threads(provider_thread_id text primary key, thread_id text, driver text, payload_json text)")
    for t, parent in (("T1", None), ("T2", "T1"), ("T3", "T1"), ("T4", "T1"), ("G", None), ("P", None), ("X", None), ("E", None)):
        db.execute("insert into orchestration_v2_projection_threads values(?,?)", (t, thread_payload(parent)))
    rows = [provider("T1", "claudeAgent", "N1"), provider("T1", "claudeAgent", "N1", 1),   # the same native id twice: counted once
            provider("T2", "claudeAgent", "N2"), provider("T4", "antigravity", "agy-1"),
            provider("G", "antigravity", "agy-2"), provider("G", "antigravity", "agy-3", 1),
            provider("P", "claudeAgent", "pending:abc"), provider("X", "claudeAgent", "N-missing")]
    db.executemany("insert into orchestration_v2_projection_provider_threads values(?,?,?,?)", rows)
    db.commit()
    db.close()


def run(args):
    return subprocess.run([sys.executable, str(SHARE / "session_cost.py"), "thread", *args], capture_output=True, text=True,
                          env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"), timeout=60)


class ThreadUsageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        t = Path(cls.tmp.name)
        cls.projects = t / "projects"
        p = cls.projects / "-proj"
        adv = [{"type": "message", "input_tokens": 1}, {"type": "advisor_message", "model": "claude-opus-5-5", "input_tokens": 5000, "output_tokens": 1000}]
        write(p / "N1.jsonl", [rec("msg_A", "2026-12-01T10:00:00Z", inp=1000, out=2000, cr=10000, cw5m=4000),
                               rec("msg_B", "2026-12-01T10:01:00Z", out=1000, iterations=adv)])
        write(p / "N1/subagents/h.jsonl", [rec("msg_C", "2026-12-01T10:02:00Z", model="claude-haiku-5-5", cr=1000, out=1000),
                                           rec("msg_A", "2026-12-01T10:05:00Z", inp=1000, out=2000, cr=10000, cw5m=4000)])
        write(p / "N2.jsonl", [rec("msg_D", "2026-12-01T10:03:00Z", inp=100)])
        cls.db = str(t / "t3.sqlite")
        build_t3(cls.db)
        cls.state = str(t / "state-not-made-yet")
        cls.u = session_cost.thread_usage("T1", cls.db, str(cls.projects))

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def cli(self, thread, *extra):
        return run([thread, "--json", "--t3-db", self.db, "--projects-root", str(self.projects), "--state-dir", self.state, *extra])

    def test_sums_match_a_hand_computation_of_every_kind(self):
        u = self.u
        # requests A, B, C, D. input 1000 + 100 (C and B have none); output 2000 + 1000 + 1000
        self.assertEqual((u["requests"], u["input_tokens"], u["output_tokens"]), (4, 1100, 4000))
        self.assertEqual((u["cache_read_tokens"], u["cache_write_5m_tokens"], u["cache_write_1h_tokens"]), (11000, 4000, 0))
        self.assertAlmostEqual(u["cost_usd"], 0.033 + 0.01 + 0.00051 + 0.0002, places=6)
        self.assertEqual(u["models"], ["claude-haiku-5-5", "claude-sonnet-5-5"])

    def test_advisor_is_priced_apart_and_kept_out_of_cost_usd(self):
        a = self.u["advisor"]
        self.assertEqual((a["requests"], a["input_tokens"], a["output_tokens"], a["model"]), (1, 5000, 1000, "claude-opus-5-5"))
        self.assertAlmostEqual(a["cost_usd"], 0.04, places=6)
        self.assertAlmostEqual(self.u["cost_total_usd"], self.u["cost_usd"] + 0.04, places=6)

    def test_by_rate_sums_equal_the_top_level_numbers(self):
        rows = {x["rate_key"]: x for x in self.u["by_rate"]}
        self.assertEqual(set(rows), {"claude-sonnet-5-5", "haiku-short"})
        self.assertAlmostEqual(sum(x["cost_usd"] for x in rows.values()), self.u["cost_usd"], places=6)
        self.assertEqual(sum(x["cache_read"] for x in rows.values()), self.u["cache_read_tokens"])
        self.assertEqual(rows["haiku-short"]["requests"], 1)

    def test_files_children_and_gaps(self):
        u = self.u
        self.assertEqual((u["files"], u["subagent_files"], u["child_threads"]), (3, 1, 3))   # N1, N1 subagent, N2; children T2, T3, T4
        self.assertEqual(u["skipped"], [{"thread": "T4", "reason": "provider-not-claude"}])
        self.assertTrue(u["incomplete"])   # T4 is on a driver with no readable transcript; T3 (no provider row) is not a gap

    def test_a_thread_with_no_gap_is_not_incomplete(self):
        u = session_cost.thread_usage("T2", self.db, str(self.projects))
        self.assertEqual((u["requests"], u["incomplete"], u["skipped"]), (1, False, []))

    def test_message_id_in_parent_and_subagent_file_counts_once(self):
        # msg_A is in N1.jsonl (10:00) and in h.jsonl (10:05): counted once, so cache read is 10000 + 1000, not 21000
        self.assertEqual(self.u["cache_read_tokens"], 11000)
        self.assertEqual(self.u["requests"], 4)

    def null_case(self, thread, reason):
        r = self.cli(thread)
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertIsNone(d["usage"])
        self.assertEqual((d["schema"], d["reason"]), (1, reason))
        return d

    def test_null_reasons_exit_zero(self):
        g = self.null_case("G", "provider-not-claude")
        self.assertEqual(g["skipped"], [{"thread": "G", "reason": "provider-not-claude"}])   # two provider rows, one entry
        self.null_case("nope", "no-thread")
        self.null_case("X", "no-session-file")
        self.null_case("P", "no-session-file")   # a `pending:` id is skipped: nothing to read
        self.null_case("E", "no-session-file")   # no provider row and no Claude descendant
        r = run(["T1", "--json", "--t3-db", "/nonexistent/t3.sqlite", "--projects-root", str(self.projects), "--state-dir", self.state])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["reason"], "db-unreadable")

    def test_missing_thread_argument_exits_two(self):
        self.assertEqual(run([]).returncode, 2)

    def test_every_call_logs_a_line_even_into_a_folder_that_does_not_exist_yet(self):
        self.cli("T1")
        lines = [json.loads(x) for x in (Path(self.state) / "log.jsonl").read_text().splitlines()]
        last = [x for x in lines if x["thread"] == "T1"][-1]
        self.assertEqual((last["action"], last["outcome"], last["requests"], last["files"]), ("thread", "ok", 4, 3))
        self.assertEqual(last["skipped"], [{"thread": "T4", "reason": "provider-not-claude"}])

    def test_without_json_a_plain_summary(self):
        r = run(["T1", "--t3-db", self.db, "--projects-root", str(self.projects), "--state-dir", self.state])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("4 requests", r.stdout)
        self.assertIn("cost_total_usd", r.stdout)
        with self.assertRaises(ValueError):
            json.loads(r.stdout)

    def test_without_json_a_null_is_one_plain_line(self):
        r = run(["G", "--t3-db", self.db, "--projects-root", str(self.projects), "--state-dir", self.state])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "thread G: no usage (provider-not-claude)")


def write_t3(path, threads, providers):
    db = sqlite3.connect(path)
    db.execute("create table orchestration_v2_projection_threads(thread_id text primary key, payload_json text)")
    db.execute("create table orchestration_v2_projection_provider_threads(provider_thread_id text primary key, thread_id text, driver text, payload_json text)")
    db.executemany("insert into orchestration_v2_projection_threads values(?,?)", threads)
    db.executemany("insert into orchestration_v2_projection_provider_threads values(?,?,?,?)", providers)
    db.commit()
    db.close()


class LoopAndCrashTest(unittest.TestCase):
    def test_a_loop_of_child_links_ends(self):
        with tempfile.TemporaryDirectory() as t:
            db = os.path.join(t, "t3.sqlite")
            write_t3(db, [("C1", thread_payload("C2")), ("C2", thread_payload("C1"))], [])
            u = session_cost.thread_usage("C1", db, os.path.join(t, "projects"))
        self.assertEqual((u["usage"], u["reason"]), (None, "no-session-file"))

    def test_an_unexpected_crash_exits_one_and_the_action_log_says_why(self):
        # a NULL payload is not a read error the reader names (those are ValueError and sqlite errors): it is a crash
        with tempfile.TemporaryDirectory() as t:
            db = os.path.join(t, "t3.sqlite")
            write_t3(db, [("J", thread_payload())], [("pt-J", "J", "claudeAgent", None)])
            state = os.path.join(t, "state")
            r = run(["J", "--json", "--t3-db", db, "--projects-root", os.path.join(t, "projects"), "--state-dir", state])
            self.assertEqual(r.returncode, 1)
            self.assertIn("TypeError", r.stderr)
            last = [json.loads(x) for x in Path(state, "log.jsonl").read_text().splitlines()][-1]
            self.assertEqual((last["thread"], last["outcome"]), ("J", "failed"))
            self.assertIn("TypeError", last["error"])


class SharedParserTest(unittest.TestCase):
    def test_log_action_makes_a_missing_folder(self):
        with tempfile.TemporaryDirectory() as t:
            d = os.path.join(t, "a", "b")
            collect.log_action(d, {"x": 1})
            self.assertEqual(json.loads(Path(d, "log.jsonl").read_text()), {"x": 1})

    def test_log_action_says_a_write_failed_and_does_not_stop_the_run(self):
        with tempfile.NamedTemporaryFile() as f, contextlib.redirect_stderr(io.StringIO()) as err:
            collect.log_action(os.path.join(f.name, "sub"), {"x": 1})   # a file where a folder should be: no raise
        self.assertRegex(err.getvalue(), "^ERROR: this run is not in the log: .*sub")

    def test_scan_takes_the_missing_cache_write_split_from_the_iterations(self):
        # the real shape: lump 4131, top-level split 3351 (1h) + 0 (5m); the other 780 (5m) sits in a later message iteration
        its = [{"type": "message", "cache_creation": {"ephemeral_1h_input_tokens": 3351, "ephemeral_5m_input_tokens": 0}},
               {"type": "advisor_message", "model": "claude-fable-5-2", "input_tokens": 9, "cache_creation": {"ephemeral_1h_input_tokens": 0, "ephemeral_5m_input_tokens": 0}},
               {"type": "message", "cache_creation": {"ephemeral_1h_input_tokens": 0, "ephemeral_5m_input_tokens": 780}}]
        r = rec("m1", "2026-12-01T10:00:00Z", cw1h=3351, iterations=its)
        r["message"]["usage"]["cache_creation_input_tokens"] = 4131
        with tempfile.TemporaryDirectory() as t:
            write(Path(t) / "p" / "s.jsonl", [r])
            q = collect.scan(os.path.join(t, "p", "s.jsonl"), root=t)["reqs"][0]
        self.assertEqual((q["cw1h"], q["cw5m"]), (3351, 780))

    def test_scan_with_no_split_follows_the_old_rule(self):
        r = rec("m1", "2026-12-01T10:00:00Z")
        r["message"]["usage"]["cache_creation_input_tokens"] = 500
        r["message"]["usage"]["cache_creation"] = {}
        with tempfile.TemporaryDirectory() as t:
            write(Path(t) / "p" / "s.jsonl", [r])
            q = collect.scan(os.path.join(t, "p", "s.jsonl"), root=t)["reqs"][0]
        self.assertEqual((q["cw1h"], q["cw5m"]), (0, 500))

    def test_scan_puts_an_unexplained_remainder_in_1h_when_the_request_asked_for_1h(self):
        r = rec("m1", "2026-12-01T10:00:00Z", cw1h=3000)
        r["message"]["usage"]["cache_creation_input_tokens"] = 4000
        r["promptCacheRequested"] = "1h"
        with tempfile.TemporaryDirectory() as t:
            write(Path(t) / "p" / "s.jsonl", [r])
            q = collect.scan(os.path.join(t, "p", "s.jsonl"), root=t)["reqs"][0]
        self.assertEqual((q["cw1h"], q["cw5m"]), (4000, 0))

    def test_owners_earliest_timestamp_wins_and_ties_go_to_the_smaller_path(self):
        o = collect.owners([("b", [{"msgid": "m", "ts": "2"}, {"msgid": "n", "ts": "1"}]), ("a", [{"msgid": "m", "ts": "3"}, {"msgid": "n", "ts": "1"}])])
        self.assertEqual((o["m"], o["n"]), (("2", "b"), ("1", "a")))


if __name__ == "__main__":
    unittest.main()
