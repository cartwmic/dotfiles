#!/usr/bin/env python3
"""Unit and CLI tests proving `agent-check stop` skips reviewers only before calling the classifier, while read-only helpers, scouts, leads, Coordinator, and Main still run."""
from __future__ import annotations

import hashlib
import json
import os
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
import t3_store  # noqa: E402
from test_agent_check import CLI, _StubHandler  # noqa: E402
from agent_check.adapters.storage import stop_thread  # noqa: E402


def _make_t3_db(t3_home: Path) -> Path:
    t3_store.add(t3_home, "orchestration_v2_projection_threads", thread_id="__seed__", payload_json="{}")
    t3_store.add(
        t3_home,
        "orchestration_v2_projection_messages",
        message_id="__seed__",
        thread_id="__seed__",
        role="user",
        created_at="2026-12-29T00:00:00Z",
        payload_json="{}",
    )
    t3_store.add(
        t3_home,
        "orchestration_v2_projection_provider_threads",
        provider_thread_id="__seed__",
        thread_id="__seed__",
        driver="codex",
        provider_instance_id="codex",
        updated_at="2026-12-29T00:00:00Z",
        payload_json="{}",
    )
    return t3_home


def _add_provider_thread(
    t3_home: Path,
    tid: str,
    native_id: str,
    *,
    driver: str = "codex",
    provider_instance_id: str = "codex",
    updated_at: str = "2026-12-29T00:00:00Z",
) -> None:
    t3_store.add(
        t3_home,
        "orchestration_v2_projection_provider_threads",
        provider_thread_id=f"pt-{tid}-{native_id}",
        thread_id=tid,
        driver=driver,
        provider_instance_id=provider_instance_id,
        updated_at=updated_at,
        payload_json=json.dumps({"nativeThreadRef": {"nativeId": native_id}}),
    )


def _add_thread(t3_home: Path, tid: str, *, payload: dict, first_user_text: str = "", scheduled: bool = False) -> None:
    t3_store.add(t3_home, "orchestration_v2_projection_threads", thread_id=tid, payload_json=json.dumps(payload))
    if first_user_text:
        msg_payload = {"text": first_user_text}
        if scheduled:
            msg_payload["scheduledTaskId"] = "sched-1"
        t3_store.add(
            t3_home,
            "orchestration_v2_projection_messages",
            message_id=f"m-{tid}",
            thread_id=tid,
            role="user",
            created_at="2026-12-29T00:00:00Z",
            payload_json=json.dumps(msg_payload),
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

    def test_split_counts_only_in_main_and_undo_keeps_model_settings(self):
        self.state.mkdir(parents=True)
        (self.state / "main-thread-id").write_text("t-main")
        (self.state / "coordinator-thread-id").write_text("t-coord")
        route = self.root / "routing.json"
        original = json.loads((REPO / "dot_config/private_agent-harness/create_system1-routing.json").read_text())
        route.write_text(json.dumps(original))
        modes = {"intent-preservation": "off", "unverified-assertion": "always"}
        (self.state / "modes.json").write_text(json.dumps(modes))
        self.base_env["AGENT_CHECK_ROUTING_FILE"] = str(route)
        _add_provider_thread(self.db, "t-main", "native-main")
        _add_thread(self.db, "t-review", payload={"workflowRun": {"workflow": "review"}})
        for action in ("split", "split"):
            result = inproc.run(CLI, "replies", action, env=self.base_env, isolated=False)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(route.read_text()), {**original, "reply_chats": {"main": "count", "coordinator": "once"}})
        main = self._run_stop("t-main")
        self.assertEqual((main.returncode, main.stdout, main.stderr), (0, "", ""))
        self.assertEqual(self._logs()[-1]["outcome"], "counted")
        payload = json.dumps({"session_id": "native-main", "last_assistant_message": "Unsupported. SCORE=0.95"})
        self.assertEqual(inproc.run(CLI, "stop", env=self.base_env, input=payload, isolated=False).returncode, 0)
        self.assertEqual(self._logs()[-1]["outcome"], "counted")
        for tid in ("t-coord", "t-lead"):
            claim = f"{tid} claim. SCORE=0.95"
            self.assertEqual(self._run_stop(tid, claim).returncode, 2)
            self.assertEqual(self._logs()[-1]["outcome"], "refused")
            repeated = self._run_stop(tid, claim)
            if tid == "t-coord":
                self.assertEqual((repeated.returncode, repeated.stdout, repeated.stderr), (0, "", ""))
                self.assertEqual(self._logs()[-1]["outcome"], "let-through")
            else:
                self.assertEqual(repeated.returncode, 2)
                self.assertEqual(self._logs()[-1]["outcome"], "refused")
        self.assertEqual(self._run_stop("t-review").returncode, 0)
        self.assertEqual(self._logs()[-1]["outcome"], "skipped-reviewer")
        self.assertEqual(inproc.run(CLI, "replies", "undo", env=self.base_env, isolated=False).returncode, 0)
        self.assertEqual(json.loads(route.read_text()), original)
        self.assertEqual(json.loads((self.state / "modes.json").read_text()), modes)
        for tid in ("t-main", "t-coord"):
            for _ in range(2):
                self.assertEqual(self._run_stop(tid, f"{tid} after undo. SCORE=0.95").returncode, 2)
                self.assertEqual(self._logs()[-1]["outcome"], "refused")

    def test_flagged_reply_with_open_decision_counts_in_main_and_refuses_once_in_coordinator(self):
        self.state.mkdir(parents=True)
        (self.state / "main-thread-id").write_text("t-main")
        (self.state / "coordinator-thread-id").write_text("t-coord")
        route = self.root / "routing.json"
        route.write_bytes((REPO / "dot_config/private_agent-harness/create_system1-routing.json").read_bytes())
        cards = self.root / "fleet-view"
        cards.write_text("#!/bin/sh\ncat <<'EOF'\n" + json.dumps({"cards": {"201": "**201. Question, 2 days old**\nAllow it?\n"}}) + "\nEOF\n")
        cards.chmod(0o755)
        self.base_env.update(AGENT_CHECK_ROUTING_FILE=str(route), MAIN_REPLY_GUARD_FLEET_VIEW_BIN=str(cards),
                             MAIN_REPLY_GUARD_LOG=str(self.root / "main-guard.jsonl"))
        self.assertEqual(inproc.run(CLI, "replies", "split", env=self.base_env, isolated=False).returncode, 0)
        reply = "Question 201 is open and the fix is live. SCORE=0.95"
        main = self._run_stop("t-main", reply)
        self.assertEqual(main.returncode, 2)
        self.assertIn("## 201.", main.stderr)
        self.assertNotIn("unverified-assertion", main.stderr)
        self.assertEqual(self._logs()[-1]["outcome"], "counted")
        coord = self._run_stop("t-coord", reply)
        self.assertEqual(coord.returncode, 2)
        self.assertNotIn("## 201.", coord.stderr)
        self.assertEqual(self._logs()[-1]["outcome"], "refused")
        self.assertEqual(self._run_stop("t-coord", reply).returncode, 0)
        self.assertEqual(self._logs()[-1]["outcome"], "let-through")

    def test_split_cannot_reenable_global_count_or_off(self):
        self.state.mkdir(parents=True)
        (self.state / "coordinator-thread-id").write_text("t-coord")
        route = self.root / "routing.json"
        route.write_bytes((REPO / "dot_config/private_agent-harness/create_system1-routing.json").read_bytes())
        self.base_env["AGENT_CHECK_ROUTING_FILE"] = str(route)
        self.assertEqual(inproc.run(CLI, "replies", "split", env=self.base_env, isolated=False).returncode, 0)
        for mode, outcome in (("count", "counted"), ("off", "skipped-off")):
            (self.state / "modes.json").write_text(json.dumps({"unverified-assertion": mode}))
            self.assertEqual(self._run_stop("t-coord").returncode, 0)
            self.assertEqual(self._logs()[-1]["outcome"], outcome)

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

    def test_quoting_a_reviewer_brief_is_not_a_role_assignment(self):
        _add_thread(self.db, "quoted", payload={"createdBy": "agent"}, first_user_text="Check this brief for me:\nSeat: Reviewer")
        self.assertEqual(self._run_stop("quoted").returncode, 2)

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

    def test_codex_native_session_id_without_t3_thread_id_resolves_reviewer_and_non_reviewer(self):
        _add_thread(self.db, "t-codex-rev", payload={"createdBy": "agent"}, first_user_text="Seat: Reviewer — Codex.\nReview PR #3172.")
        _add_provider_thread(self.db, "t-codex-rev", "019b1234-rev-native-id")
        _add_thread(self.db, "t-codex-lead", payload={"createdBy": "agent"}, first_user_text="Seat: Lead — Codex.\nOwn Change B.")
        _add_provider_thread(self.db, "t-codex-lead", "019b1234-lead-native-id")
        _add_thread(self.db, "t-codex-scout", payload={"createdBy": "agent"}, first_user_text="Seat: Scout — Codex.\nSearch files.")
        _add_provider_thread(self.db, "t-codex-scout", "019b1234-scout-native-id")

        payload_rev = json.dumps({"session_id": "019b1234-rev-native-id", "last_assistant_message": "T3 Code doesn't have workflows. SCORE=0.95"})
        res_rev = inproc.run(CLI, "stop", env=self.base_env, input=payload_rev, timeout=15, isolated=False)
        self.assertEqual(res_rev.returncode, 0, res_rev.stderr)
        row = self._logs()[-1]
        self.assertEqual(row["outcome"], "skipped-reviewer")
        self.assertEqual(row["attempts"], 0)
        self.assertEqual(_StubHandler.requests_seen, [])

        for idx, native_id in enumerate(("019b1234-lead-native-id", "019b1234-scout-native-id"), 1):
            with self.subTest(native_id=native_id):
                payload = json.dumps({"session_id": native_id, "last_assistant_message": f"T3 Code doesn't have workflows ({native_id}). SCORE=0.95"})
                res = inproc.run(CLI, "stop", env=self.base_env, input=payload, timeout=15, isolated=False)
                self.assertEqual(res.returncode, 2, res.stderr)
                self.assertEqual(self._logs()[-1]["outcome"], "refused")
                self.assertEqual(len(_StubHandler.requests_seen), idx)

    def test_reviewer_child_thread_under_lead_parent_is_skipped(self):
        _add_thread(self.db, "t-lead-parent", payload={"createdBy": "agent"}, first_user_text="Seat: Lead — Opus 4.7.\nOwn Change B.")
        _add_thread(
            self.db,
            "thread:subagent:rev-child-1",
            payload={"createdBy": "agent", "lineage": {"parentThreadId": "t-lead-parent"}},
            first_user_text="Seat: Reviewer — Opus 4.7.\nReview PR #3172.",
        )
        _add_thread(
            self.db,
            "thread:subagent:rev-child-wf",
            payload={"createdBy": "agent", "lineage": {"parentThreadId": "t-lead-parent"}, "workflowRun": {"workflow": "review"}},
            first_user_text="Check this diff.",
        )
        for tid in ("thread:subagent:rev-child-1", "thread:subagent:rev-child-wf"):
            with self.subTest(tid=tid):
                res = self._run_stop(tid)
                self.assertEqual(res.returncode, 0, res.stderr)
                row = self._logs()[-1]
                self.assertEqual(row["outcome"], "skipped-reviewer")
                self.assertEqual(row["attempts"], 0)
        self.assertEqual(_StubHandler.requests_seen, [])

    def test_missing_thread_or_db_fails_open_to_running_check(self):
        prev = os.environ.get("T3CODE_HOME")
        os.environ["T3CODE_HOME"] = str(self.root / "nonexistent")
        try:
            self.assertIsNone(stop_thread("t-unknown", None)[1])
            self.assertIsNone(stop_thread("", None)[1])
        finally:
            if prev is None:
                os.environ.pop("T3CODE_HOME", None)
            else:
                os.environ["T3CODE_HOME"] = prev


if __name__ == "__main__":
    unittest.main()
