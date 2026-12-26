#!/usr/bin/env python3
"""scripts/decision-measures.py: M1 to M9 of the decision inbox, from fixture files (a workflows.jsonl and a copy of T3's table).

    python3 tests/t3-workflows/test_decision_measures.py
"""
from __future__ import annotations

import argparse
import datetime
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts/decision-measures.py"
MAIN = "a6ef7baf-c273-4a3e-91f8-535cef4d7aaf"
HOUR_AGO = "2026-12-22T10:00:00"
STATE = tempfile.TemporaryDirectory()  # each run of the script writes a line to its own log: never to the real one


_spec = importlib.util.spec_from_file_location("decision_measures", SCRIPT)
MEASURES = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(MEASURES)


def run(*args: str):
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, timeout=60, env={**os.environ, "XDG_STATE_HOME": STATE.name})


def d(**kw):
    return {"workflow": "decision", "stage": "decision", **kw}


class Measures(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.dir = Path(self.td.name)
        self.addCleanup(self.td.cleanup)
        self.log = self.dir / "workflows.jsonl"
        self.db = self.dir / "statev2.sqlite"

    def write_log(self, rows):
        self.log.write_text("".join(json.dumps(r) + "\n" for r in rows) + "not json\n", encoding="utf-8")

    def write_db(self, messages, table="orchestration_v2_projection_messages"):
        con = sqlite3.connect(self.db)
        con.execute(f"create table {table} (thread_id text, role text, created_at text, payload_json text)")
        for thread, role, at, text in messages:
            con.execute(f"insert into {table} values (?,?,?,?)", (thread, role, at, json.dumps({"text": text})))
        con.commit()
        con.close()

    def test_answer_measures_from_the_log(self):
        self.write_log([
            d(run="r1", key="a", outcome="opened", urgent=False),
            d(run="r1", key="a", outcome="answered", choice="pick", choiceValid=True, reasonMissing=False, hasReason=True, waitMs=1000, answeredBy="Main"),
            d(run="r2", key="b", outcome="answered", choice="other", choiceValid=True, reasonMissing=False, hasReason=True, waitMs=3000, answeredBy="Michael"),
            d(run="r3", key="c", outcome="answered", choice="other", choiceValid=False, rawChoice="yse", reasonMissing=False, hasReason=False, waitMs=5000, answeredBy="Main"),
            d(run="r4", key="e", outcome="answered", choice="merge", choiceValid=True, reasonMissing=True, hasReason=False, waitMs=7000, answeredBy="Main"),
            d(run="r5", key="f", outcome="timeout", waitMs=9),
            d(run="r6", key="g", outcome="withdrawn", waitMs=47000),
            d(run="r6", key="g", outcome="withdrawn", waitMs=47050),
            {"workflow": "vouch", "stage": "decision", "outcome": "answered"},
        ])
        r = run("--log", str(self.log), "--db", str(self.dir / "none.sqlite"))
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual((out["opened"], out["answered"], out["withdrawn"], out["timeouts"]), (1, 4, 1, 1))
        self.assertEqual(out["m1_wait_ms_median"], 4000)
        self.assertEqual(out["m1_wait_ms_per_key"]["b"], 3000)
        self.assertEqual(out["m2_other_of_window"], 1, "a bad choice recorded as other is not counted as other")
        self.assertEqual(out["m3_answered_by"], {"Main": 3, "Michael": 1})
        self.assertEqual(out["m6_bad_signals_of_window"], 2)
        self.assertEqual(out["m6_note"], "0 expected: T3 refuses a bad choice, a missing required reason and a non-JSON value at signal time (probed on T3 0.1.16); it is an assumption, not probed, that a bare string, null or array answer is refused too; this only counts a bad answer that got past T3")
        self.assertNotIn("above 2", (SCRIPT.read_text(encoding="utf-8")).lower(), "M6 has no change-course trigger: T3 refuses bad answers before the workflow sees them")
        first2 = json.loads(run("--log", str(self.log), "--db", str(self.dir / "none.sqlite"), "--first", "2").stdout)
        self.assertEqual((first2["window"], first2["m3_answered_by"]), (2, {"Main": 1, "Michael": 1}))

    def test_only_a_card_the_owner_dismissed_counts_as_dismissed(self):
        rows = [d(run=f"r{i}", key=f"k{i}", outcome="answered") for i in range(4)] + [d(run="r4", key="k4", outcome="answered", choice="dismissed")]
        rows += [d(run="expired", key="expired", outcome="timeout"), d(run="withdrawn", key="withdrawn", outcome="withdrawn"), d(run="replaced", key="replaced", outcome="withdrawn")] + [d(run="r1", key="k1", outcome="opened", postedIn="main"), d(run="r2", key="k2", outcome="opened", postedIn="coordinator"), d(run="r3", key="k3", outcome="opened", postedIn="nowhere"), d(run="r4", key="k4", outcome="opened")]
        self.assertEqual(MEASURES.change_course(rows, {}, HOUR_AGO), {"m7_dismissed": ["k4"], "m7_dismissed_share": 0.2, "m8_lost_answers": [], "m8_check": [], "m9_coordinator_not_told": ["k1", "k3"], "change_course": False}, "1 in 5 is not above it")
        self.assertTrue(MEASURES.change_course(rows + [d(run="r5", key="k5", outcome="answered", choice="dismissed")], {}, HOUR_AGO)["change_course"], "2 of 6 is")
        again = MEASURES.change_course(rows + [rows[4], rows[-2]], {}, HOUR_AGO)
        self.assertEqual((again["m7_dismissed"], again["m9_coordinator_not_told"], again["change_course"]), (["k4"], ["k1", "k3"], False), "a restart writes a row twice: it is one card")
        none = MEASURES.change_course([], {}, HOUR_AGO)
        self.assertEqual((none["m7_dismissed_share"], none["change_course"]), (None, False), "no cards yet")

    def test_an_answer_t3_does_not_show_after_an_hour_is_lost(self):
        answered = d(run="r1", key="k1", outcome="answered")
        old, young = "2026-12-22T09:59:59Z", "2026-12-22T10:30:00Z"
        unsure = d(run="r1", key="k1", outcome="reply-unconfirmed", thread="t", utc=old)
        absent = {**unsure, "outcome": "reply-undelivered"}
        forward = {**d(run="r1", key="k1", outcome="card-answer-forward-failed", utc=old), "stage": "forward-gate"}
        for name, rows, found, lost, check in (
            ("it did not arrive", [answered, absent], {1: False}, 1, 0),
            ("it timed out", [answered, unsure], {1: False}, 1, 0),
            ("a restart ran the step again and wrote a second row", [answered, unsure, {**absent, "detail": "again"}], {1: False, 2: False}, 1, 0),
            ("the second row is the one that counts", [answered, absent, {**unsure, "utc": young}], {1: False, 2: False}, 0, 1),
            ("it reached neither the lead nor its gate", [answered, unsure, {**forward, "thread": "t"}], {1: False, 2: False}, 2, 0),
            ("a restart ran the gate's step again: first its gate was not found, then the send failed", [answered, forward, {**forward, "thread": "t"}], {2: False}, 1, 0),
            ("it never reached its gate", [answered, forward], {1: False}, 1, 0),
            ("it is in the thread: late, or passed on", [answered, unsure], {1: True}, 0, 0),
            ("the hour is not over", [answered, {**unsure, "utc": young}], {1: False}, 0, 1),
            ("nothing here can tell", [answered, absent], {}, 0, 1),
            ("it failed for everyone and there is no thread to look in", [answered, {**absent, "told": [{"thread": "c", "state": "absent"}]}], {}, 1, 0),
            ("one of the others may have it", [answered, {**absent, "told": [{"thread": "c", "state": "unknown"}]}], {}, 0, 1),
            ("a notice failed, there was no answer", [d(run="r1", key="k1", outcome="off"), absent], {1: False}, 0, 0),
        ):
            with self.subTest(name):
                out = MEASURES.change_course(rows, found, HOUR_AGO)
                self.assertEqual((len(out["m8_lost_answers"]), len(out["m8_check"]), out["change_course"]), (lost, check, lost > 0))

    def test_a_time_without_a_zone_is_utc(self):
        for text, want in (("2026-12-22", "2026-12-22T00:00:00"), ("2026-12-22 10:15", "2026-12-22T10:15:00"), ("2026-12-22T11:15+01:00", "2026-12-22T10:15:00"), ("2026-12-22T10:15Z", "2026-12-22T10:15:00")):
            self.assertEqual(MEASURES.utc_time(text), want, text)
        with self.assertRaisesRegex(argparse.ArgumentTypeError, "yesterday"):
            MEASURES.utc_time("yesterday")

    def test_the_command_reads_since_the_log_and_t3s_record_together(self):
        def failed(run, outcome, thread, utc="2026-12-22T00:10:00Z"):
            return [d(utc=utc, run=run, key=run, outcome="answered"), d(utc=utc, run=run, key=run, outcome=outcome, thread=thread, detail="x", told=[])]
        now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.write_log([
            *failed("old", "reply-undelivered", "lead", "2026-12-01T00:00:00Z"),
            *failed("passed-on", "reply-undelivered", "lead"), *failed("came-late", "reply-unconfirmed", "mcp:lead"), *failed("unseen", "reply-unconfirmed", "lead"),
            *failed("no-thread", "reply-undelivered", ""), *failed("just-now", "reply-unconfirmed", "lead", now), *failed("gate", "card-answer-forward-failed", "coord"), *failed("elsewhere", "reply-unconfirmed", "far"),
        ])
        self.write_db([
            ("mcp:lead", "user", "2026-12-22T10:05:00Z", "Passed on by the Coordinator:\nDecision passed-on: pick.\n(answered by Main)"),
            ("mcp:lead", "user", "2026-12-22T10:05:00Z", "Decision came-late: pick.\n(answered by Main)"),
            ("mcp:lead", "assistant", "2026-12-22T10:05:00Z", "Decision unseen: not a message to the thread"),
            ("other", "user", "2026-12-22T10:05:00Z", "Decision unseen: another thread"),
            ("coord", "user", "2026-12-22T10:05:00Z", "Card gate answers gate run-9:ask (ask ask):\nx"),
        ])
        r = run("--log", str(self.log), "--db", str(self.db), "--since", "2026-12-22")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual(([x["key"] for x in out["m8_lost_answers"]], [x["key"] for x in out["m8_check"]], out["change_course"]), (["unseen", "no-thread"], ["just-now", "elsewhere"], True))
        logged = json.loads((Path(STATE.name) / "decision-measures/log.jsonl").read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual([logged[k] for k in ("outcome", "since", "answered", "m7_dismissed", "m8_lost_answers", "m8_check")], ["change-course", "2026-12-22T00:00:00", 7, 0, 2, 2])
        self.assertEqual(run("--log", str(self.log), "--since", "yesterday").returncode, 2)

    def test_m2_checks_any_20_answers_not_just_the_first_20(self):
        rows = [d(run=f"r{i}", key=f"k{i}", outcome="answered", choice="pick", choiceValid=True, answeredBy="Main") for i in range(20)]
        rows += [d(run=f"o{i}", key=f"o{i}", outcome="answered", choice="other", choiceValid=True, answeredBy="Main") for i in range(15)]
        self.write_log(rows)
        out = json.loads(run("--log", str(self.log), "--db", str(self.dir / "none.sqlite")).stdout)
        self.assertEqual(out["answered"], 35)
        self.assertEqual(out["m2_other_of_window"], 15)
        self.assertEqual(out["window"], 20)

    def test_per_day_counts_count_each_message_once(self):
        self.write_db([
            (MAIN, "user", "2026-12-07T10:00:00Z", "Coordinator: fyi one"),
            (MAIN, "user", "2026-12-07T11:00:00Z", "Coordinator: fyi two"),
            (MAIN, "user", "2026-12-07T12:00:00Z", "Coordinator: URGENT: the thing"),
            (MAIN, "user", "2026-12-07T13:00:00Z", "URGENT: plain"),
            (MAIN, "user", "2026-12-08T09:00:00Z", "Coordinator: today"),
            (MAIN, "user", "2026-12-08T09:05:00Z", "Coordinator, on #1456 the thing"),
            (MAIN, "user", "2026-12-08T09:06:00Z", "urgent: Michael's own lowercase chat"),
            (MAIN, "user", "2026-12-08T09:07:00Z", "coordinator: Michael's own lowercase chat"),
            (MAIN, "assistant", "2026-12-08T09:01:00Z", "Coordinator: not a user message"),
            ("other-thread", "user", "2026-12-08T09:02:00Z", "Coordinator: another thread"),
        ])
        r = run("--log", str(self.log), "--db", str(self.db))
        self.assertEqual(r.returncode, 0, r.stderr)
        days = {x["day"]: (x["m4"], x["m5"]) for x in json.loads(r.stdout)["m4_m5_per_day"]}
        self.assertEqual(days, {"2026-12-07": (2, 2), "2026-12-08": (2, 0)})

    def test_a_changed_schema_says_so_and_exits_non_zero(self):
        self.write_db([(MAIN, "user", "2026-12-08T09:00:00Z", "x")], table="some_other_table")
        r = run("--log", str(self.log), "--db", str(self.db))
        self.assertEqual(r.returncode, 1)
        self.assertIn("schema changed", r.stderr)
        logged = json.loads((Path(STATE.name) / "decision-measures/log.jsonl").read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(logged["outcome"], "failed")
        self.assertEqual(logged["operation"], "query_db")
        self.assertEqual(logged["path"], str(self.db))
        self.assertIn("schema changed", logged["error"])
        self.assertTrue(logged["action_id"])
        self.assertEqual(logged["first"], 20)

    def test_proof_rows_are_not_counted(self):
        # the live proof card (decision-open with a key starting proof-, plan section 4) writes decision rows: M1 to M9 skip them
        self.write_log([
            d(run="r1", key="k1", outcome="answered", choice="pick", choiceValid=True, answeredBy="Main"),
            d(run="p1", key="proof-cli-20261209-1", outcome="answered", choice="other", choiceValid=True, answeredBy="Main"),
            d(run="p2", key="proof-cli-20261209-2", outcome="answered", choice="pick", choiceValid=False, answeredBy="Main"),
        ])
        out = json.loads(run("--log", str(self.log), "--db", str(self.dir / "none.sqlite")).stdout)
        self.assertEqual(out["answered"], 1, "only the real decision is counted")
        self.assertEqual(out["m2_other_of_window"], 0)
        self.assertEqual(out["m6_bad_signals_of_window"], 0)


if __name__ == "__main__":
    unittest.main()
