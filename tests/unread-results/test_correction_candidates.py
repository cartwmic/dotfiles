"""Private correction capture and lookup."""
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
import unread_results as ur  # noqa: E402

MSG_TABLE = "orchestration_v2_projection_messages"
THREAD_TABLE = "orchestration_v2_projection_threads"
UNREAD_PY = REPO_ROOT / "dot_local/share/agent-harness/workflow_clients/unread_results.py"
AGENT_CASES_CLI = REPO_ROOT / "dot_local/bin/executable_agent-cases"


def _add_msg(
    t3_home: Path,
    mid: str,
    tid: str,
    role: str,
    created_at: str,
    text: str,
    created_by: str | None = None,
    updated_at: str | None = None,
) -> None:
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
        updated_at=updated_at or created_at,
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
            reply_ids=("a1",),
        )
        self.assertTrue(res["created"])
        self.assertEqual(res["record"]["reply_ids"], ["a1"])

        raw_store = self.candidates_path.read_text(encoding="utf-8")
        self.assertNotIn(secret_phrase, raw_store)
        self.assertNotIn(paraphrase, raw_store)
        self.assertNotIn("PrivateServerName", raw_store)
        self.assertEqual(stat.S_IMODE(self.candidates_path.stat().st_mode), 0o600)

        looked = cc.lookup_candidate("u1", db_path=self.db_path, candidates_path=self.candidates_path)
        self.assertEqual(looked["owner_text"], paraphrase)
        self.assertEqual([r["message_id"] for r in looked["earlier_replies"]], ["a1"])
        self.assertNotIn("a3", [r["message_id"] for r in looked["earlier_replies"]])

    def test_older_and_cross_thread_citation_keeps_only_cited_reply_and_excludes_post_correction_edits(self) -> None:
        old_thread = "thread-main-old"
        old_reply_id = "message:provider:claudeAgent:native-item:msg_old%3Atext%3A0"
        cite_url = (
            "[Assistant quote](t3-citation://v1/env1/thread-main-old/"
            "message%3Aprovider%3AclaudeAgent%3Anative-item%3Amsg_old%253Atext%253A0"
            "?text=only+you+can+open+it)"
        )
        _add_thread(self.t3_home, old_thread, "2026-12-15T14:04:00Z")
        _add_thread(self.t3_home, self.thread_id, "2026-12-15T14:25:00Z")
        _add_msg(self.t3_home, old_reply_id, old_thread, "assistant", "2026-12-15T14:04:00Z", "so only you can open it with Browse paired.")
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
        self.assertEqual(res["record"]["reply_ids"], [old_reply_id])

        _add_msg(
            self.t3_home,
            "a_streaming",
            self.thread_id,
            "assistant",
            "2026-12-15T14:24:00Z",
            "Edited after owner replied",
            updated_at="2026-12-15T14:26:00Z",
        )
        _add_msg(self.t3_home, "u_overlap", self.thread_id, "user", "2026-12-15T14:25:00Z", "Wrong format.", "user")
        cc.capture_candidate("u_overlap", reply_ids=("a_streaming",), db_path=self.db_path, sign_in_path=self.sign_in, candidates_path=self.candidates_path)
        looked = cc.lookup_candidate("u_overlap", db_path=self.db_path, candidates_path=self.candidates_path)
        self.assertEqual(looked["earlier_replies"], [])
        self.assertEqual(looked["post_correction_edited_reply_ids"], ["a_streaming"])

    def test_busy_chat_keeps_both_selected_replies(self) -> None:
        _add_thread(self.t3_home, self.thread_id, "2026-12-27T05:00:00Z")
        _add_msg(self.t3_home, "u0", self.thread_id, "user", "2026-12-27T01:00:00Z", "start", "user")
        _add_msg(self.t3_home, "a1", self.thread_id, "assistant", "2026-12-27T01:01:00Z", "first reply")
        for i in range(210):
            _add_msg(self.t3_home, f"agent_{i:03d}", self.thread_id, "user", f"2026-12-27T02:{i // 60:02d}:{i % 60:02d}Z", "Coordinator FYI", "agent")
        _add_msg(self.t3_home, "a2", self.thread_id, "assistant", "2026-12-27T04:00:00Z", "second reply")
        _add_msg(self.t3_home, "u1", self.thread_id, "user", "2026-12-27T05:00:00Z", "Both of those were wrong.", "user")

        res = cc.capture_candidate("u1", reply_ids=("a1", "a2"), db_path=self.db_path, sign_in_path=self.sign_in, candidates_path=self.candidates_path)
        self.assertEqual(res["record"]["reply_ids"], ["a1", "a2"])

    def test_rejects_assistant_self_correction_and_agent_messages_with_reasons(self) -> None:
        _add_thread(self.t3_home, self.thread_id, "2026-12-27T01:03:00Z")
        _add_msg(self.t3_home, "a1", self.thread_id, "assistant", "2026-12-27T01:00:00Z", "First reply.")
        _add_msg(self.t3_home, "a2", self.thread_id, "assistant", "2026-12-27T01:02:00Z", "Actually my first reply was wrong.")
        _add_msg(self.t3_home, "agent_u", self.thread_id, "user", "2026-12-27T01:03:00Z", "Coordinator: correction.", "agent")

        batch = cc.capture_batch(
            ["a2", "agent_u", "nonexistent"],
            db_path=self.db_path,
            sign_in_path=self.sign_in,
            candidates_path=self.candidates_path,
        )
        self.assertEqual(batch["captured"], 0)
        self.assertEqual(batch["rejected"], 3)
        self.assertEqual(batch["rejected_reasons"].get("not_owner"), 2)
        self.assertEqual(batch["rejected_reasons"].get("not_found"), 1)
        self.assertEqual(cc.list_candidates(self.candidates_path), [])

    def test_no_guess_when_target_is_uncertain(self):
        tid = self.thread_id
        _add_thread(self.t3_home, tid, "2026-12-27T10:12:00Z")
        _add_msg(self.t3_home, "recent", tid, "assistant", "2026-12-27T10:00:00Z", "unrelated")
        _add_msg(self.t3_home, "owner", tid, "user", "2026-12-27T10:01:00Z", "Earlier count was wrong", "user")
        _add_msg(self.t3_home, "later", tid, "assistant", "2026-12-27T10:02:00Z", "later")
        options = dict(db_path=self.db_path, candidates_path=self.candidates_path)
        cc.capture_batch(["owner"], {"owner": ("later", "owner")}, **options)
        unresolved = cc.lookup_candidate("owner", **options)
        self.assertTrue(unresolved["needs_reply"])
        self.assertEqual(unresolved["earlier_replies"], [])
        cc.capture_candidate("owner", reply_ids=("recent",), **options)
        self.assertEqual(len(cc.list_candidates(self.candidates_path)), 1)
        self.assertFalse(cc.lookup_candidate("owner", **options)["needs_reply"])

    def test_missing_db_is_transient(self) -> None:
        missing_db = self.tmp / "missing.sqlite"
        with self.assertRaises(cc.CandidateIOError):
            cc.capture_batch(
                ["u1"],
                db_path=missing_db,
                sign_in_path=self.sign_in,
                candidates_path=self.candidates_path,
            )

    def test_sync_selectively_captures_corrections_and_shares_default_state_dir_with_cli(self):
        self.check_sync("AGENT_OPS_STATE_DIR")

    def test_sync_with_fleet_override(self):
        self.check_sync("FLEET_VIEW_STATE")

    def check_sync(self, override):
        custom_state_dir = self.tmp / "custom-state"
        state_path = (custom_state_dir if override == "FLEET_VIEW_STATE" else self.tmp / "xdg/agent-ops") / "unread-results.json"
        log_path = custom_state_dir / "main-turn-sync.jsonl"
        _add_thread(self.t3_home, self.thread_id, "2026-12-27T10:12:00Z")
        _add_msg(self.t3_home, "a1", self.thread_id, "assistant", "2026-12-27T10:00:00Z", "PrivateServerName has only one server running.")
        _add_msg(self.t3_home, "u_ok", self.thread_id, "user", "2026-12-27T10:02:00Z", "looks good, thanks", "user")
        _add_msg(self.t3_home, "a2", self.thread_id, "assistant", "2026-12-27T10:04:00Z", "Here is a long table of all items.")
        _add_msg(self.t3_home, "u_corr_fact", self.thread_id, "user", "2026-12-27T10:05:00Z", "Not true, two servers are running.", "user")
        _add_msg(self.t3_home, "u_corr_fmt", self.thread_id, "user", "2026-12-27T10:07:00Z", "I asked for a one-line summary, not a table.", "user")
        _add_msg(self.t3_home, "agent1", self.thread_id, "user", "2026-12-27T10:08:00Z", "Coordinator: routine note.", "agent")

        self.assertIn("request, format, or instruction", ur.SYNC_SYSTEM_PROMPT)

        fake_runner = self.tmp / "fake-sorter.py"
        fake_runner.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, re, sys\n"
            "sys_prompt = os.environ.get('UNREAD_RESULTS_SYSTEM_PROMPT', '')\n"
            "assert 'request, format, or instruction' in sys_prompt, 'missing correction rule in system prompt'\n"
            "prompt = sys.stdin.read()\n"
            "assert 'corrections' in prompt, 'missing corrections instruction in pass1 prompt'\n"
            "corrections = []\n"
            "for block in prompt.split('---'):\n"
            "    m = re.search(r'\\] (OWNER|OWNER_VOICE) id=([^\\s\\n]+)\\n(.*)', block, re.S)\n"
            "    if not m:\n"
            "        continue\n"
            "    mid, body = m.group(2), m.group(3).lower()\n"
            "    if 'not true' in body or 'not a table' in body:\n"
            "        corrections.append(dict(message_id=mid, reply_ids=['a1' if 'not true' in body else 'a2']))\n"
            "assert 'MAIN id=a1' in prompt.split('<messages>')[0] and 'MAIN id=a2' in prompt and 'reply_ids' in sys_prompt\n"
            "corrections.append(dict(message_id='agent1', reply_ids=['a2']))\n"
            "if os.getenv('DROP_DB'): os.rename(os.environ['DROP_DB'], os.environ['DROP_DB']+'.away')\n"
            "out = {'adds': [], 'updates': [], 'corrections': corrections}\n"
            "print(json.dumps({'result': json.dumps(out), 'total_cost_usd': 0.0}))\n",
            encoding="utf-8",
        )
        fake_runner.chmod(0o755)

        env = os.environ.copy()
        env.pop("CORRECTION_CANDIDATES_PATH", None)
        env.pop("UNREAD_RESULTS_STATE", None)
        env.pop("FLEET_VIEW_STATE", None)
        env.pop("AGENT_OPS_STATE_DIR", None)
        env.update(
            {
                override: str(custom_state_dir),
                "XDG_STATE_HOME": str(self.tmp / "xdg"),
                "UNREAD_RESULTS_RUNNER": f"{sys.executable} {fake_runner}",
                "UNREAD_RESULTS_MODEL": "test-small-model",
                "UNREAD_RESULTS_SIGN_IN": str(self.sign_in),
                "UNREAD_RESULTS_SCRUB_TERMS": str(self.scrub_file),
                "UNREAD_RESULTS_NOW": "2026-12-27T10:15:00Z",
            }
        )

        cursor = {"created_at": "2026-12-27T10:00:00Z", "message_id": "a1"}
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps({**ur.empty_store(), "cursors": {self.thread_id: cursor}}))
        cmd = [
            sys.executable, "-I", str(UNREAD_PY), "sync", "--thread", self.thread_id,
            "--db", str(self.db_path), "--sign-in", str(self.sign_in), "--log", str(log_path),
        ]
        failed = subprocess.run(cmd, env={**env, "DROP_DB": str(self.db_path)}, capture_output=True, text=True)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("correction capture failed", failed.stderr)
        self.assertEqual(json.loads(state_path.read_text())["cursors"][self.thread_id]["created_at"], cursor["created_at"])
        Path(str(self.db_path) + ".away").rename(self.db_path)
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        res = json.loads(proc.stdout)
        self.assertEqual(res["corrections_captured"], 2)
        self.assertEqual(res["corrections_existing"], 0)
        self.assertEqual(res["corrections_rejected"], 1)
        store = custom_state_dir / "correction-candidates.jsonl"
        for content in (store.read_text(), log_path.read_text()):
            for private in ("PrivateServerName", "two servers", "long table", "one-line summary"):
                self.assertNotIn(private, content)

        self.assertEqual(json.loads(state_path.read_text())["cursors"][self.thread_id]["message_id"], "agent1")
        again = subprocess.run(cmd, env=env, capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(again.stdout)["messages"], 0)
        p_list = subprocess.run(["node", str(AGENT_CASES_CLI), "candidates"], env=env, capture_output=True, text=True, check=False)
        self.assertEqual(p_list.returncode, 0, p_list.stderr)
        listed = json.loads(p_list.stdout)
        mids = [r["message_id"] for r in listed["candidates"]]
        self.assertEqual(mids, ["u_corr_fact", "u_corr_fmt"])
        self.assertNotIn("u_ok", mids)

        p_dup = subprocess.run(
            ["node", str(AGENT_CASES_CLI), "capture", "--message-id", "u_corr_fact", "--db", str(self.db_path), "--sign-in", str(self.sign_in)],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(p_dup.returncode, 0, p_dup.stderr)
        dup_res = json.loads(p_dup.stdout)
        self.assertFalse(dup_res["created"])
        self.assertEqual(dup_res["record"]["sources"], ["auto", "manual"])

        p_lkp = subprocess.run(
            ["node", str(AGENT_CASES_CLI), "candidate-lookup", "--message-id", "u_corr_fact", "--db", str(self.db_path)],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(p_lkp.returncode, 0, p_lkp.stderr)
        looked = json.loads(p_lkp.stdout)
        self.assertEqual(looked["owner_text"], "Not true, two servers are running.")
        self.assertEqual([r["message_id"] for r in looked["earlier_replies"]], ["a1"])
        rows = [json.loads(line) for line in store.read_text().splitlines()]
        self.assertEqual([r["reply_ids"] for r in rows], [["a1"], ["a2"]])

    def test_unavailable_quote_and_large_manual_lookup(self):
        tid = self.thread_id
        _add_thread(self.t3_home, tid, "2026-12-27T10:12:00Z")
        _add_msg(self.t3_home, "other", tid, "assistant", "2026-12-27T10:02:00Z", "unrelated")
        _add_msg(self.t3_home, "owner", tid, "user", "2026-12-27T10:03:00Z", f"[quote](t3-citation://v1/env/{tid}/old?text=wrong) incorrect", "user")
        def cli(cmd, *args):
            proc = subprocess.run(["node", str(AGENT_CASES_CLI), cmd, "--candidates", str(self.candidates_path), *args],
                                  capture_output=True, text=True, env={**os.environ, "AGENT_OPS_STATE_DIR": str(self.tmp)})
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return json.loads(proc.stdout)
        args = ["--message-id", "owner", "--db", str(self.db_path)]
        self.assertTrue(cli("capture", *args)["created"])
        self.assertEqual(cli("candidates")["count"], 1)
        before = cli("candidate-lookup", *args)
        self.assertEqual(before["missing_reply_ids"], ["old"])
        self.assertEqual(before["earlier_replies"], [])
        large = "x" * 1100000
        _add_msg(self.t3_home, "old", tid, "assistant", "2026-12-27T10:01:00Z", large)
        replies = cli("candidate-lookup", *args)["earlier_replies"]
        self.assertEqual([r["message_id"] for r in replies], ["old"])
        self.assertEqual(len(replies[0]["text"]), len(large))


if __name__ == "__main__":
    unittest.main()
