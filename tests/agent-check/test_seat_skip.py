#!/usr/bin/env python3
"""Unit and CLI tests proving `agent-check stop` skips reviewers only before calling the classifier, while read-only helpers, scouts, leads, Coordinator, and Main still run."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
sys.path.insert(0, str(REPO / "dot_local/share/agent-harness"))

import inproc  # noqa: E402
from test_agent_check import CLI, _StubHandler  # noqa: E402
from agent_check.adapters.storage import stop_seat_skip  # noqa: E402


def _make_t3_db(t3_home: Path) -> Path:
    db = t3_home / "userdata/statev2.sqlite"
    db.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE orchestration_v2_projection_threads "
            "(thread_id TEXT PRIMARY KEY, payload_json TEXT)"
        )
        conn.execute(
            "CREATE TABLE orchestration_v2_projection_messages "
            "(message_id TEXT PRIMARY KEY, thread_id TEXT, role TEXT, created_at TEXT, payload_json TEXT)"
        )
    return db


def _add_thread(db: Path, tid: str, *, payload: dict, first_user_text: str = "", scheduled: bool = False) -> None:
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO orchestration_v2_projection_threads (thread_id, payload_json) VALUES (?, ?)",
            (tid, json.dumps(payload)),
        )
        if first_user_text:
            msg_payload = {"text": first_user_text}
            if scheduled:
                msg_payload["scheduledTaskId"] = "sched-1"
            conn.execute(
                "INSERT OR REPLACE INTO orchestration_v2_projection_messages "
                "(message_id, thread_id, role, created_at, payload_json) VALUES (?, ?, 'user', '2026-12-29T00:00:00Z', ?)",
                (f"m-{tid}", tid, json.dumps(msg_payload)),
            )


class StopSeatSkipTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
        threading.Thread(target=cls.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.t3_home = self.root / "t3"
        self.db = _make_t3_db(self.t3_home)
        self.xdg_state = self.root / "xdg-state"
        self.state = self.xdg_state / "agent-ops"
        _StubHandler.behavior = "ok"
        _StubHandler.requests_seen = []
        self.base_env = {
            "HOME": str(self.root),
            "PATH": os.environ["PATH"],
            "XDG_STATE_HOME": str(self.xdg_state),
            "AGENT_OPS_STATE_DIR": str(self.state),
            "AGENT_OPS_LOG": str(self.state / "agent-check.jsonl"),
            "AGENT_HARNESS_GUARD_LOG": str(self.root / "guard.jsonl"),
            "T3CODE_HOME": str(self.t3_home),
            "OPENROUTER_API_KEY": "sk-or-v1-test-local",
            "AGENT_CHECK_ALLOW_TEST_LOOPBACK": "1",
            "OPENROUTER_API_BASE": f"http://127.0.0.1:{self.server.server_port}/api/v1/systemone",
        }

    def _run_stop(self, thread_id: str, text: str = "T3 Code doesn't have workflows. SCORE=0.95"):
        payload = json.dumps({"session_id": thread_id, "last_assistant_message": text})
        env = {**self.base_env, "T3CODE_THREAD_ID": thread_id}
        return inproc.run(CLI, "stop", env=env, input=payload, timeout=15, isolated=False)

    def _logs(self):
        p = self.state / "agent-check.jsonl"
        return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()] if p.exists() else []

    def test_reviewer_threads_are_skipped_before_classifier(self):
        _add_thread(self.db, "t-rev-seat", payload={"createdBy": "agent"}, first_user_text="Seat: Reviewer — Opus 4.7.\nCheck PR #1.")
        _add_thread(self.db, "t-rev-wf", payload={"createdBy": "agent", "workflowRun": {"workflow": "review", "step": "review-opus"}}, first_user_text="Review this PR.")
        for tid in ("t-rev-seat", "t-rev-wf"):
            with self.subTest(tid=tid):
                res = self._run_stop(tid)
                self.assertEqual(res.returncode, 0, res.stderr)
                row = self._logs()[-1]
                self.assertEqual(row["outcome"], "skipped-reviewer")
                self.assertEqual(row["attempts"], 0)
                self.assertEqual(row["input_tokens"], 0)
        self.assertEqual(_StubHandler.requests_seen, [])

    def test_readonly_helpers_and_callers_cache_are_not_skipped(self):
        _add_thread(self.db, "t-scout", payload={"createdBy": "agent"}, first_user_text="Seat: Scout — Haiku.\nRead files.")
        _add_thread(self.db, "t-steward-ro", payload={"createdBy": "agent", "workflowRun": {"workflow": "steward-retro", "step": "run-steward"}}, first_user_text="Daily retro.")
        _add_thread(self.db, "thread:subagent:sub-1", payload={"createdBy": "agent", "lineage": {"parentThreadId": "t-scout"}}, first_user_text="Helper task.")
        cache_dir = self.xdg_state / "agent-harness/callers"
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / hashlib.sha256(b"t-cached-ro").hexdigest()).write_text("read-only", encoding="utf-8")

        for idx, tid in enumerate(("t-scout", "t-steward-ro", "thread:subagent:sub-1", "t-cached-ro"), 1):
            with self.subTest(tid=tid):
                res = self._run_stop(tid, text=f"T3 Code doesn't have workflows ({tid}). SCORE=0.95")
                self.assertEqual(res.returncode, 2, res.stderr)
                self.assertIn("unverified-assertion", res.stderr)
                row = self._logs()[-1]
                self.assertEqual(row["outcome"], "refused")
                self.assertEqual(len(_StubHandler.requests_seen), idx)

    def test_leads_coordinator_and_main_still_run_and_refuse_unverified_assertions(self):
        _add_thread(self.db, "t-lead", payload={"createdBy": "agent"}, first_user_text="Seat: Lead — Opus 4.7.\nOwn Change B.")
        _add_thread(self.db, "t-coord", payload={"createdBy": "agent"}, first_user_text="Seat: Coordinator — Opus 4.7.\nTrack work.")
        _add_thread(self.db, "t-main", payload={"createdBy": "user"}, first_user_text="How is Change B going?")

        for idx, tid in enumerate(("t-lead", "t-coord", "t-main"), 1):
            with self.subTest(tid=tid):
                res = self._run_stop(tid, text=f"T3 Code doesn't have workflows ({tid}). SCORE=0.95")
                self.assertEqual(res.returncode, 2, res.stderr)
                self.assertIn("unverified-assertion", res.stderr)
                row = self._logs()[-1]
                self.assertEqual(row["outcome"], "refused")
                self.assertEqual(len(_StubHandler.requests_seen), idx)

    def test_missing_thread_or_db_fails_open_to_running_check(self):
        prev = os.environ.get("T3CODE_HOME")
        os.environ["T3CODE_HOME"] = str(self.root / "nonexistent")
        try:
            self.assertIsNone(stop_seat_skip("t-unknown"))
            self.assertIsNone(stop_seat_skip(""))
        finally:
            if prev is None:
                os.environ.pop("T3CODE_HOME", None)
            else:
                os.environ["T3CODE_HOME"] = prev


if __name__ == "__main__":
    unittest.main()
