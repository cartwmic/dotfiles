#!/usr/bin/env python3
"""The counting program that a look-back job sends to a linked computer (steward-checks/count_days.py), run as it runs there: `python3 -I`, in a small made-up home.

    python3 tests/t3-workflows/test_count_days.py
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROGRAM = Path(__file__).resolve().parents[2] / "dot_local/share/steward-checks/count_days.py"
NOW = datetime.now(timezone.utc)
SECRET = "please keep THIS sentence private"


def ago(hours):
    return (NOW - timedelta(hours=hours)).isoformat()


class CountDays(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.home = Path(td.name)

    def log(self, name, *rows, tail=""):
        path = self.home / ".local/state" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r) + "\n" for r in rows) + tail)

    def session(self, name, *rows):
        path = self.home / ".claude/projects/p" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows))

    def runs(self, *rows):
        """rows: (app, status, hours ago)"""
        db = self.home / ".t3/userdata/statev2.sqlite"
        db.parent.mkdir(parents=True)
        c = sqlite3.connect(db)
        c.execute("create table orchestration_v2_projection_threads (thread_id text, updated_at text)")
        c.execute("create table orchestration_v2_projection_runs (thread_id text, provider_instance_id text, status text, requested_at text)")
        for i, (app, status, hours) in enumerate(rows):
            at = ago(hours).replace("+00:00", "Z")
            c.execute("insert into orchestration_v2_projection_threads values (?, ?)", (str(i), at))
            c.execute("insert into orchestration_v2_projection_runs values (?, ?, ?, ?)", (str(i), app, status, at))
        c.commit()
        c.close()

    def count(self, days="1"):
        r = subprocess.run([sys.executable, "-I", str(PROGRAM), days], env={"HOME": str(self.home), "PATH": os.environ["PATH"]}, capture_output=True, text=True, timeout=60)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        line, check = r.stdout.splitlines()
        self.assertEqual(check, "CHECK " + hashlib.sha256(line.encode()).hexdigest()[:16])
        self.assertNotIn("private", r.stdout)
        return json.loads(line)

    def test_an_empty_home_names_every_log_as_missing_and_counts_nothing(self):
        out = self.count()
        self.assertEqual(out["missing"], ["refused actions", "small-model checks", "scheduled runs", "landings", "public-text checks", "T3 runs", "Claude session files"])
        self.assertEqual((out["logs"], out["failed"], out["t3_runs"], out["refused"], out["landed"]), ({}, {}, {}, {}, 0))
        self.assertEqual((out["days"], out["program"]), (1, hashlib.sha256(PROGRAM.read_bytes().strip()).hexdigest()[:16]))

    def test_it_counts_each_log_within_the_days_asked_for(self):
        self.log("agent-harness/guard.jsonl", {"ts": ago(30), "action": "refuse", "rule": "old"}, {"ts": ago(3), "action": "refuse", "rule": "merge"}, {"ts": ago(2), "action": "deny", "rule": "merge:x"},
                 {"ts": ago(2), "action": "allow", "rule": "merge"}, {"ts": ago(1), "action": "refuse", "door": "launch"})
        self.log("agent-ops/agent-check.jsonl", {"utc": ago(3), "action": "stop", "rule": "claims", "outcome": "refused", "cost_usd": 0.25}, {"utc": ago(2), "action": "stop", "rule": "claims", "outcome": "pass", "cost_usd": 0.5},
                 {"utc": ago(2), "action": "stop", "rule": "claims", "outcome": "skipped-no-numbers"}, {"utc": ago(2), "action": "triage", "outcome": "info", "cost_usd": None})
        self.log("agent-ops/workflows.jsonl", {"utc": ago(3), "workflow": "job-a", "action": "scheduled-run", "outcome": "turn-failed", "detail": SECRET}, {"utc": ago(2), "workflow": "job-a", "action": "scheduled-run", "outcome": "healthy"},
                 {"utc": ago(2), "workflow": "job-b", "action": "scheduled-run", "outcome": "skipped-disabled"}, {"utc": ago(2), "workflow": "job-c", "action": "other", "outcome": "healthy"})
        self.log("coordinator/actions.jsonl", {"ts": ago(3), "action": "land", "stage": "result", "outcome": "merged"}, {"ts": ago(3), "action": "land", "stage": "result", "outcome": "refused", "reason": SECRET},
                 {"ts": ago(3), "action": "land", "stage": "merge", "outcome": "refused"}, {"ts": ago(2), "action": "owner-override", "stage": "result", "outcome": "approved"})
        self.log("public-text-check/log.jsonl", {"utc": ago(3), "outcome": "refused"}, {"utc": ago(3), "outcome": "pass"})
        self.runs(("seat-lead", "completed", 2), ("seat-lead", "failed", 3), ("seat-lead", "failed", 4), ("pi", "completed", 1), ("pi", "failed", 50))
        bad = {"type": "tool_result", "tool_use_id": "1", "is_error": True, "content": SECRET}
        self.session("a.jsonl", {"timestamp": ago(2), "message": {"content": [bad]}}, {"timestamp": ago(2), "message": {"content": [bad, {**bad, "tool_use_id": "2"}]}}, {"timestamp": ago(30), "message": {"content": [{**bad, "tool_use_id": "3"}]}})
        out = self.count()
        self.assertEqual(out["refused"], {"merge": 2, "launch": 1, "public-text-check": 1})
        self.assertEqual(out["small_models"], {"claims": {"calls": 2, "refused": 1, "usd": 0.75}, "watchdog-triage": {"calls": 1, "refused": 0, "usd": 0}})
        self.assertEqual(out["scheduled"], {"job-a": {"turn-failed": 1, "healthy": 1}})
        self.assertEqual((out["landed"], out["landings_refused"]), (2, 1))
        self.assertEqual(out["t3_runs"], {"seat-lead": {"completed": 1, "failed": 2}, "pi": {"completed": 1}})
        self.assertEqual(out["failed_tool_calls"], 2)
        self.assertEqual((out["missing"], out["failed"]), ([], {}))
        self.assertEqual(out["logs"]["refused actions"], {"rows": 4, "last": ago(1)[:16], "skipped": 0})
        self.assertEqual(self.count("7")["refused"]["old"], 1)

    def test_very_small_costs_add_up_and_a_row_for_all_checks_together_is_no_check(self):
        self.log("agent-ops/agent-check.jsonl", *[{"utc": ago(1), "action": "stop", "rule": "claims", "outcome": "pass", "cost_usd": 0.00002}] * 100, {"utc": ago(1), "action": "stop", "rule": "all", "outcome": "pass"})
        self.assertEqual(self.count()["small_models"], {"claims": {"calls": 100, "refused": 0, "usd": 0.002}})

    def test_text_where_a_name_is_expected_is_other(self):
        self.log("agent-harness/guard.jsonl", {"ts": ago(1), "action": "refuse", "rule": SECRET}, {"ts": ago(1), "action": "refuse", "rule": "x" * 80})
        self.log("agent-ops/agent-check.jsonl", {"utc": ago(1), "action": SECRET, "outcome": "refused"})
        self.log("agent-ops/workflows.jsonl", {"utc": ago(1), "workflow": SECRET, "action": "scheduled-run", "outcome": SECRET})
        self.runs((SECRET, SECRET, 1))
        out = self.count()
        self.assertEqual((out["refused"], list(out["small_models"]), out["scheduled"], out["t3_runs"]), ({"other": 2}, ["other"], {"other": {"other": 1}}, {"other": {"other": 1}}))

    def test_a_row_it_cannot_read_is_skipped_and_said(self):
        good = {"ts": ago(2), "action": "refuse", "rule": "merge"}
        self.log("agent-harness/guard.jsonl", "a text", {**good, "ts": ago(30)}, good, ["a list"], {**good, "ts": 5}, {**good, "ts": ago(-5)}, {**good, "rule": ["merge"]}, good, tail='{"ts": "' + ago(1))
        out = self.count()
        self.assertEqual(out["refused"], {"merge": 2})
        self.assertEqual(out["logs"]["refused actions"], {"rows": 2, "last": ago(2)[:16], "skipped": 5}, "the one before an older good row is not of this time")

    def test_a_log_that_is_there_and_cannot_be_read_is_not_missing(self):
        (self.home / ".local/state/coordinator/actions.jsonl").mkdir(parents=True)
        db = self.home / ".t3/userdata/statev2.sqlite"
        db.parent.mkdir(parents=True)
        db.write_text("not a database " + SECRET * 50)
        out = self.count()
        self.assertEqual(out["failed"], {"landings": "IsADirectoryError", "T3 runs": "DatabaseError"})
        self.assertNotIn("landings", out["missing"])


if __name__ == "__main__":
    unittest.main()
