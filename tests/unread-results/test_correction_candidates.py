"""Tests for pointer-only owner correction capture and on-demand lookup (AGENT-783)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tests/support"))
import t3_store  # noqa: E402

WC_DIR = REPO_ROOT / "dot_local/share/agent-harness/workflow_clients"
if str(WC_DIR) not in sys.path:
    sys.path.insert(0, str(WC_DIR))

import correction_candidates as cc  # noqa: E402

MSG_TABLE = "orchestration_v2_projection_messages"
THREAD_TABLE = "orchestration_v2_projection_threads"
UNREAD_PY = REPO_ROOT / "dot_local/share/agent-harness/workflow_clients/unread_results.py"
AGENT_CASES_CLI = REPO_ROOT / "dot_local/bin/executable_agent-cases"


def _add_msg(t3_home: Path, mid: str, tid: str, role: str, created_at: str, text: str, created_by: str | None = None) -> None:
    payload: dict[str, object] = {"text": text}
    if created_by is not None:
        payload["createdBy"] = created_by
    t3_store.add(
        t3_home,
        MSG_TABLE,
        message_id=mid,
        thread_id=tid,
        role=role,
        created_at=created_at,
        payload_json=json.dumps(payload),
    )


def _add_thread(t3_home: Path, tid: str, updated_at: str) -> None:
    t3_store.add(
        t3_home,
        THREAD_TABLE,
        thread_id=tid,
        project_id="proj-main",
        title="Main",
        updated_at=updated_at,
        deleted_at=None,
    )


class CorrectionCandidatesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="corr-cand-test-")
        self.tmp = Path(self._tmp.name)
        self.t3_home = self.tmp / "t3"
        self.db_path = self.t3_home / "userdata/statev2.sqlite"
        self.sign_in = self.tmp / "owner-sign-in"
        self.sign_in.write_text("voice-secret-token\n", encoding="utf-8")
        self.scrub_file = self.tmp / "scrub-terms"
        self.scrub_file.write_text("PrivateServerName\n", encoding="utf-8")
        self.candidates_path = self.tmp / "correction-candidates.jsonl"
        self.thread_id = "thread-main-1"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_paraphrase_and_scrubbed_names_capture_without_copying_text(self) -> None:
        secret_phrase = "PrivateServerName has a second power cord"
        paraphrase = "They do not have a second cord at all."
        _add_thread(self.t3_home, self.thread_id, "2026-12-27T01:12:00Z")
        _add_msg(self.t3_home, "u0", self.thread_id, "user", "2026-12-27T01:00:00Z", "check power", "user")
        _add_msg(self.t3_home, "a1", self.thread_id, "assistant", "2026-12-27T01:05:00Z", secret_phrase)
        _add_msg(self.t3_home, "a2", self.thread_id, "assistant", "2026-12-27T01:06:00Z", "Also only 1 of 117 jobs has a deadline.")
        _add_msg(self.t3_home, "u1", self.thread_id, "user", "2026-12-27T01:10:00Z", paraphrase, "user")
        _add_msg(self.t3_home, "a3", self.thread_id, "assistant", "2026-12-27T01:12:00Z", "You are right, I was wrong about the cord.")

        res = cc.capture_candidate(
            "u1",
            db_path=self.db_path,
            sign_in_path=self.sign_in,
            candidates_path=self.candidates_path,
            source="auto",
        )
        self.assertTrue(res["created"])
        self.assertEqual(res["record"]["reply_ids"], ["a1", "a2"])

        raw_store = self.candidates_path.read_text(encoding="utf-8")
        self.assertNotIn(secret_phrase, raw_store)
        self.assertNotIn(paraphrase, raw_store)
        self.assertNotIn("PrivateServerName", raw_store)
        self.assertEqual(stat.S_IMODE(self.candidates_path.stat().st_mode), 0o600)

        looked = cc.lookup_candidate("u1", db_path=self.db_path, candidates_path=self.candidates_path)
        self.assertEqual(looked["owner_text"], paraphrase)
        self.assertEqual([r["message_id"] for r in looked["earlier_replies"]], ["a1", "a2"])
        self.assertNotIn("a3", [r["message_id"] for r in looked["earlier_replies"]])

    def test_older_cited_reply_outside_recent_window_is_linked(self) -> None:
        old_reply_id = "message:provider:claudeAgent:native-item:msg_old%3Atext%3A0"
        cite_url = (
            "[Assistant quote](t3-citation://v1/env1/thread-main-1/"
            "message%3Aprovider%3AclaudeAgent%3Anative-item%3Amsg_old%253Atext%253A0"
            "?text=only+you+can+open+it)"
        )
        _add_thread(self.t3_home, self.thread_id, "2026-12-15T14:23:00Z")
        _add_msg(self.t3_home, "u0", self.thread_id, "user", "2026-12-15T14:00:00Z", "status?", "user")
        _add_msg(self.t3_home, old_reply_id, self.thread_id, "assistant", "2026-12-15T14:04:00Z", "so only you can open it with Browse paired.")
        _add_msg(self.t3_home, "u_mid", self.thread_id, "user", "2026-12-15T14:10:00Z", "unrelated question", "user")
        _add_msg(self.t3_home, "a_mid", self.thread_id, "assistant", "2026-12-15T14:15:00Z", "unrelated answer")
        _add_msg(self.t3_home, "u_corr", self.thread_id, "user", "2026-12-15T14:23:00Z", f"{cite_url} Not true, use computer use.", "user")

        res = cc.capture_candidate(
            "u_corr",
            db_path=self.db_path,
            sign_in_path=self.sign_in,
            candidates_path=self.candidates_path,
            source="auto",
        )
        self.assertTrue(res["created"])
        self.assertIn(old_reply_id, res["record"]["reply_ids"])
        self.assertIn("a_mid", res["record"]["reply_ids"])
        self.assertEqual(res["record"]["reply_ids"][0], old_reply_id)

    def test_manual_and_auto_capture_dedupe_to_one_row(self) -> None:
        _add_thread(self.t3_home, self.thread_id, "2026-12-27T01:05:00Z")
        _add_msg(self.t3_home, "a1", self.thread_id, "assistant", "2026-12-27T01:00:00Z", "Claim one.")
        _add_msg(self.t3_home, "u1", self.thread_id, "user", "2026-12-27T01:05:00Z", "That is wrong.", "user")

        r1 = cc.capture_candidate("u1", db_path=self.db_path, sign_in_path=self.sign_in, candidates_path=self.candidates_path, source="auto")
        r2 = cc.capture_candidate("u1", db_path=self.db_path, sign_in_path=self.sign_in, candidates_path=self.candidates_path, source="manual")
        self.assertTrue(r1["created"])
        self.assertFalse(r2["created"])
        rows = cc.list_candidates(self.candidates_path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["sources"], ["auto", "manual"])

    def test_rejects_assistant_self_correction_and_agent_messages(self) -> None:
        _add_thread(self.t3_home, self.thread_id, "2026-12-27T01:03:00Z")
        _add_msg(self.t3_home, "a1", self.thread_id, "assistant", "2026-12-27T01:00:00Z", "First reply.")
        _add_msg(self.t3_home, "a2", self.thread_id, "assistant", "2026-12-27T01:02:00Z", "Actually my first reply was wrong.")
        _add_msg(self.t3_home, "agent_u", self.thread_id, "user", "2026-12-27T01:03:00Z", "Coordinator: correction.", "agent")

        for bad_id in ("a2", "agent_u", "nonexistent"):
            with self.assertRaises(cc.CandidateError):
                cc.capture_candidate(bad_id, db_path=self.db_path, sign_in_path=self.sign_in, candidates_path=self.candidates_path)
        self.assertEqual(cc.list_candidates(self.candidates_path), [])

    def test_unread_results_sync_auto_captures_corrections_end_to_end(self) -> None:
        state_path = self.tmp / "catchup-memo.json"
        log_path = self.tmp / "main-turn-sync.jsonl"
        _add_thread(self.t3_home, self.thread_id, "2026-12-27T10:06:00Z")
        _add_msg(self.t3_home, "a1", self.thread_id, "assistant", "2026-12-27T10:00:00Z", "PrivateServerName has only one server running.")
        _add_msg(self.t3_home, "u1", self.thread_id, "user", "2026-12-27T10:05:00Z", "Not true, two servers are running.", "user")
        _add_msg(self.t3_home, "agent1", self.thread_id, "user", "2026-12-27T10:06:00Z", "Coordinator: routine note.", "agent")

        fake_runner = self.tmp / "fake-sorter.py"
        fake_runner.write_text(
            "#!/usr/bin/env python3\n"
            "import json, re, sys\n"
            "prompt = sys.stdin.read()\n"
            "ids = re.findall(r'\\bid=([^\\s\\n]+)', prompt)\n"
            "out = {'adds': [], 'updates': [], 'corrections': ids}\n"
            "print(json.dumps({'result': json.dumps(out), 'total_cost_usd': 0.0}))\n",
            encoding="utf-8",
        )
        fake_runner.chmod(0o755)

        env = os.environ.copy()
        env.update(
            {
                "UNREAD_RESULTS_RUNNER": f"{sys.executable} {fake_runner}",
                "UNREAD_RESULTS_MODEL": "test-small-model",
                "UNREAD_RESULTS_STATE": str(state_path),
                "UNREAD_RESULTS_LOG": str(log_path),
                "UNREAD_RESULTS_SIGN_IN": str(self.sign_in),
                "UNREAD_RESULTS_SCRUB_TERMS": str(self.scrub_file),
                "UNREAD_RESULTS_NOW": "2026-12-27T10:10:00Z",
            }
        )

        proc = subprocess.run(
            [
                sys.executable, "-I", str(UNREAD_PY), "sync",
                "--thread", self.thread_id,
                "--since", "2026-12-27T09:00:00Z",
                "--db", str(self.db_path),
                "--sign-in", str(self.sign_in),
                "--state", str(state_path),
                "--log", str(log_path),
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        res = json.loads(proc.stdout)
        self.assertEqual(res["corrections_captured"], 1)
        self.assertEqual(res["corrections_existing"], 0)
        self.assertGreaterEqual(res["corrections_rejected"], 1)

        cand_file = state_path.parent / "correction-candidates.jsonl"
        self.assertTrue(cand_file.is_file())
        rows = cc.list_candidates(cand_file)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["message_id"], "u1")
        self.assertEqual(rows[0]["reply_ids"], ["a1"])
        self.assertNotIn("PrivateServerName", cand_file.read_text(encoding="utf-8"))
        self.assertNotIn("Not true", log_path.read_text(encoding="utf-8"))

    def test_cli_capture_list_and_lookup(self) -> None:
        _add_thread(self.t3_home, self.thread_id, "2026-12-27T01:05:00Z")
        _add_msg(self.t3_home, "a1", self.thread_id, "assistant", "2026-12-27T01:00:00Z", "Old claim.")
        _add_msg(self.t3_home, "u1", self.thread_id, "user", "2026-12-27T01:05:00Z", "Not true.", "user")

        env = os.environ.copy()
        env["AGENT_OPS_STATE_DIR"] = str(self.tmp)

        p1 = subprocess.run(
            ["node", str(AGENT_CASES_CLI), "capture", "--message-id", "u1", "--db", str(self.db_path), "--sign-in", str(self.sign_in), "--candidates", str(self.candidates_path)],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(p1.returncode, 0, p1.stderr)
        self.assertTrue(json.loads(p1.stdout)["created"])

        p2 = subprocess.run(
            ["node", str(AGENT_CASES_CLI), "candidates", "--candidates", str(self.candidates_path)],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(p2.returncode, 0, p2.stderr)
        self.assertEqual(json.loads(p2.stdout)["count"], 1)

        p3 = subprocess.run(
            ["node", str(AGENT_CASES_CLI), "candidate-lookup", "--message-id", "u1", "--db", str(self.db_path), "--candidates", str(self.candidates_path)],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(p3.returncode, 0, p3.stderr)
        looked = json.loads(p3.stdout)
        self.assertEqual(looked["owner_text"], "Not true.")
        self.assertEqual([r["message_id"] for r in looked["earlier_replies"]], ["a1"])


if __name__ == "__main__":
    unittest.main()
