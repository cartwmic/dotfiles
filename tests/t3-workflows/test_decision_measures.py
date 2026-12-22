#!/usr/bin/env python3
"""scripts/decision-measures.py: M1 to M6 of the decision inbox, from fixture files (a workflows.jsonl and a copy of T3's table).

    python3 tests/t3-workflows/test_decision_measures.py
"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts/decision-measures.py"
MAIN = "a6ef7baf-c273-4a3e-91f8-535cef4d7aaf"


def run(*args: str):
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, timeout=60)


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
            {"workflow": "vouch", "stage": "decision", "outcome": "answered"},
        ])
        r = run("--log", str(self.log), "--db", str(self.dir / "none.sqlite"))
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual((out["opened"], out["answered"], out["timeouts"]), (1, 4, 1))
        self.assertEqual(out["m1_wait_ms_median"], 4000)
        self.assertEqual(out["m1_wait_ms_per_key"]["b"], 3000)
        self.assertEqual(out["m2_other_of_window"], 1, "a bad choice recorded as other is not counted as other")
        self.assertEqual(out["m3_answered_by"], {"Main": 3, "Michael": 1})
        self.assertEqual(out["m6_bad_signals_of_window"], 2)
        self.assertEqual(out["m6_note"], "0 expected: T3 refuses a bad choice, a missing required reason and a non-JSON value at signal time (probed on T3 0.1.16); it is an assumption, not probed, that a bare string, null or array answer is refused too; this only counts a bad answer that got past T3")
        self.assertNotIn("above 2", (SCRIPT.read_text(encoding="utf-8")).lower(), "M6 has no change-course trigger: T3 refuses bad answers before the workflow sees them")
        first2 = json.loads(run("--log", str(self.log), "--db", str(self.dir / "none.sqlite"), "--first", "2").stdout)
        self.assertEqual((first2["window"], first2["m3_answered_by"]), (2, {"Main": 1, "Michael": 1}))

    def test_a_dismissed_card_is_told_apart_from_a_replaced_and_a_closed_one(self):
        def closed(card, outcome):
            return {"utc": "2026-12-22T11:00:00Z", "workflow": "decision-open", "stage": "decision-open", "outcome": outcome, "card": card}
        old = [d(utc="2026-12-01T00:00:00Z", run="old", key="old", outcome="reply-undelivered", detail="x")]
        ended = [d(utc="2026-12-22T10:00:00Z", run=f"r{i}", key=f"k{i}", outcome="answered", choice="pick", choiceValid=True) for i in range(4)]
        ended += [d(utc="2026-12-22T10:00:00Z", run=r, key=r, outcome="timeout") for r in ("replaced", "closed", "dismissed")]
        shown = [d(utc="2026-12-22T09:00:00Z", run="r0", key="k0", outcome="opened", mainNotified=True),
                 d(utc="2026-12-22T09:00:00Z", run="r1", key="k1", outcome="opened", mainNotified=False)]
        base = old + shown + ended + [closed("replaced", "card-superseded"), closed("closed", "card-closed")]

        def measure(rows, *args):
            self.write_log(rows)
            return json.loads(run("--log", str(self.log), "--db", str(self.dir / "none.sqlite"), *args).stdout)
        out = measure(base, "--since", "2026-12-22")
        self.assertEqual((out["m7_dismissed"], out["m7_dismissed_share"], out["m8_lost_answers"], out["m9_not_shown_in_main"], out["change_course"]),
                         (["dismissed"], 0.143, [], ["k1"], False))
        self.assertTrue(measure(base)["change_course"], "one lost answer is enough")
        more = [d(utc="2026-12-22T10:00:00Z", run="again", key="again", outcome="timeout")]
        self.assertTrue(measure(base + more, "--since", "2026-12-22")["change_course"], "2 of 8 is above 1 in 5")
        stuck = {**d(utc="2026-12-22T10:30:00Z", run="r2", key="k2", outcome="card-answer-forward-failed", detail="gate"), "stage": "forward-gate"}
        out = measure(base + [stuck], "--since", "2026-12-22")
        self.assertEqual(([x["key"] for x in out["m8_lost_answers"]], out["change_course"]), (["k2"], True), "an answer that never reached its gate is lost too")
        for since in ("2026-12-22 10:15", "2026-12-22T11:15+01:00", "2026-12-22T10:15Z"):
            out = measure(base, "--since", since)
            self.assertEqual((out["answered"], out["timeouts"], out["opened"]), (0, 0, 0), f"{since} is a time in UTC, not a text to compare")
        self.assertEqual(measure(base, "--since", "2026-12-22 09:30")["answered"], 4)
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


    def test_proof_rows_are_not_counted(self):
        # the live proof card (decision-open with a key starting proof-, plan section 4) writes decision rows: M1 to M6 skip them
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
