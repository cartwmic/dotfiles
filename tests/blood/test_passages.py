#!/usr/bin/env python3
"""blood/passages: end-to-end tests of compiled binary, WAL-safe SQLite capture, loopback System One, and record-only hook."""
from __future__ import annotations

import http.server
import json
import os
import sqlite3
import stat
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

from blood_toolchain import require_compiler

REPO = Path(__file__).resolve().parents[2]


class _MockSystemOneHandler(http.server.BaseHTTPRequestHandler):
    requests_seen: list[tuple[str, str, str]] = []
    fail_mode = False

    def log_message(self, format, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length).decode("utf-8")
        auth = self.headers.get("Authorization", "")
        self.__class__.requests_seen.append((self.path, auth, body))
        if self.__class__.fail_mode:
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b'{"error":"boom"}')
            return
        data = json.loads(body)
        model = data["model"]
        text = data["state"]["text"]
        instr = data["questions"]["q1"]["instructions"]
        yes = False
        if "Run the nightly backup?" in text and "request information" in instr:
            yes = True
        elif "1 yes" in text and "make a choice" in instr:
            yes = True
        elif "1 yes" in text and "accept, decline" in instr:
            yes = True
        elif "I will verify it tomorrow." in text and "undertake future action" in instr:
            yes = True
        resp = json.dumps({"model": model, "answers": {"q1": {"noul": 0.92 if yes else 0.08}}}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(resp)))
        self.end_headers()
        self.wfile.write(resp)


def _create_wal_db(db_path: Path, thread_id: str) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute(
        """
        CREATE TABLE orchestration_v2_projection_messages (
            message_id TEXT PRIMARY KEY,
            thread_id TEXT NOT NULL,
            run_id TEXT,
            node_id TEXT,
            role TEXT NOT NULL,
            streaming INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            payload_json TEXT NOT NULL
        )
        """
    )
    rows = [
        (
            "a1",
            thread_id,
            "r1",
            "n1",
            "assistant",
            0,
            "2026-12-30T01:00:00Z",
            "2026-12-30T01:00:00Z",
            json.dumps({"text": "1. Run the nightly backup?", "createdBy": "assistant"}),
        ),
        (
            "u-auto",
            thread_id,
            "r1b",
            "n1b",
            "user",
            0,
            "2026-12-30T01:00:30Z",
            "2026-12-30T01:00:30Z",
            json.dumps({"text": "automated notice", "createdBy": "agent"}),
        ),
        (
            "u1",
            thread_id,
            "r2",
            "n2",
            "user",
            0,
            "2026-12-30T01:01:00Z",
            "2026-12-30T01:01:00Z",
            json.dumps({"text": "1 yes", "createdBy": "user"}),
        ),
    ]
    conn.executemany(
        "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    return conn


class PassagesLiveTests(unittest.TestCase):
    _build_dir: tempfile.TemporaryDirectory | None = None
    _binary: Path | None = None
    server: http.server.ThreadingHTTPServer
    port: int
    thread: threading.Thread

    @classmethod
    def setUpClass(cls) -> None:
        env_bin = os.environ.get("PASSAGES_TEST_BIN")
        if env_bin and Path(env_bin).is_file():
            cls._binary = Path(env_bin)
        else:
            blood = require_compiler()
            cls._build_dir = tempfile.TemporaryDirectory(prefix="passages-blood-test-")
            out = Path(cls._build_dir.name) / "passages"
            db = Path(cls._build_dir.name) / "db"
            db.mkdir()
            built = subprocess.run(
                [blood, "--db", str(db), "build", "--release", "-o", str(out)],
                cwd=REPO / "blood/passages",
                capture_output=True,
                text=True,
                timeout=180,
            )
            if built.returncode != 0:
                raise RuntimeError(f"blood build failed:\n{built.stdout}\n{built.stderr}")
            cls._binary = out
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockSystemOneHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        if cls._build_dir is not None:
            cls._build_dir.cleanup()

    def setUp(self) -> None:
        _MockSystemOneHandler.requests_seen.clear()
        _MockSystemOneHandler.fail_mode = False

    def _env(self, state_dir: Path, db_path: Path, thread_id: str) -> dict[str, str]:
        env = os.environ.copy()
        env["XDG_STATE_HOME"] = str(state_dir)
        env["PASSAGES_T3_DB"] = str(db_path)
        env["PASSAGES_THREAD_ID"] = thread_id
        env["PASSAGES_ALLOW_TEST_LOOPBACK"] = "1"
        env["PASSAGES_API_BASE"] = f"http://127.0.0.1:{self.port}/api/v1/systemone"
        env["PASSAGES_API_KEY"] = "sk-or-v1-test-live-passages"
        env["PASSAGES_DISABLE_OP"] = "1"
        return env

    def test_capture_reads_uncheckpointed_wal_skips_automated_and_is_idempotent(self) -> None:
        assert self._binary is not None
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path = root / "statev2.sqlite"
            state_dir = root / "state"
            tid = "thread-wal-test"
            conn = _create_wal_db(db_path, tid)
            try:
                wal = Path(f"{db_path}-wal")
                self.assertTrue(wal.exists() and wal.stat().st_size > 0, "expected uncheckpointed WAL")
                env = self._env(state_dir, db_path, tid)

                r1 = subprocess.run([str(self._binary), "capture", "--thread", tid], env=env, capture_output=True, text=True, check=False)
                self.assertEqual(r1.returncode, 0, r1.stderr)
                s1 = json.loads(r1.stdout)
                self.assertEqual(s1["tagged_messages"], 2)
                self.assertEqual(s1["skipped_messages"], 0)
                self.assertGreaterEqual(s1["total_tags"], 2)

                self.assertTrue(_MockSystemOneHandler.requests_seen)
                for _, auth, _ in _MockSystemOneHandler.requests_seen:
                    self.assertEqual(auth, "Bearer sk-or-v1-test-live-passages")

                req_before = len(_MockSystemOneHandler.requests_seen)
                r2 = subprocess.run([str(self._binary), "capture", "--thread", tid], env=env, capture_output=True, text=True, check=False)
                self.assertEqual(r2.returncode, 0, r2.stderr)
                s2 = json.loads(r2.stdout)
                self.assertEqual(s2["tagged_messages"], 0)
                self.assertEqual(s2["skipped_messages"], 2)
                self.assertEqual(len(_MockSystemOneHandler.requests_seen), req_before)

                r3 = subprocess.run([str(self._binary), "capture", "--thread", tid, "--rebuild"], env=env, capture_output=True, text=True, check=False)
                self.assertEqual(r3.returncode, 0, r3.stderr)
                s3 = json.loads(r3.stdout)
                self.assertEqual(s3["tagged_messages"], 2)

                # Voice-assistant message authenticated via owner-sign-in is captured (unlike unauthenticated agent notice)
                sign_in_file = root / "owner-sign-in"
                sign_in_file.write_text("voice-client-99\n", encoding="utf-8")
                voice_env = env.copy()
                voice_env["PASSAGES_SIGN_IN"] = str(sign_in_file)
                conn.execute(
                    "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        "message:mcp:client%3Avoice-client-99:thread-send:v1",
                        tid,
                        "r-voice",
                        "n-voice",
                        "user",
                        0,
                        "2026-12-30T01:02:00Z",
                        "2026-12-30T01:02:00Z",
                        json.dumps({"text": "1 yes", "createdBy": "agent"}),
                    ),
                )
                conn.commit()
                rv = subprocess.run([str(self._binary), "capture", "--thread", tid], env=voice_env, capture_output=True, text=True, check=False)
                self.assertEqual(rv.returncode, 0, rv.stderr)
                sv = json.loads(rv.stdout)
                self.assertEqual(sv["tagged_messages"], 1)

                # Read saved records and verify linked decision tag + private file mode 0600
                rr = subprocess.run([str(self._binary), "read", "--thread", tid, "--message", "u1"], env=env, capture_output=True, text=True, check=False)
                self.assertEqual(rr.returncode, 0, rr.stderr)
                recs = json.loads(rr.stdout)
                self.assertEqual(len(recs), 1)
                tags = recs[0]["tags"]
                self.assertTrue(any(t["kind"] == "decision" and t["target"] and t["target"]["message_id"] == "a1" for t in tags))

                runs_log = (state_dir / "passages" / "runs.jsonl").read_text()
                self.assertNotIn("Run the nightly backup", runs_log)
                self.assertNotIn("1 yes", runs_log)

                msg_files = list((state_dir / "passages" / "threads").rglob("*.json"))
                self.assertEqual(len(msg_files), 3)
                for mf in msg_files:
                    self.assertEqual(stat.S_IMODE(mf.stat().st_mode), 0o600)
            finally:
                conn.close()

    def test_hook_tags_stop_reply_ignores_other_threads_and_fails_open(self) -> None:
        assert self._binary is not None
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path = root / "statev2.sqlite"
            state_dir = root / "state"
            tid = "thread-main-hook"
            conn = _create_wal_db(db_path, tid)
            try:
                env = self._env(state_dir, db_path, tid)

                other_env = env.copy()
                other_env["T3CODE_THREAD_ID"] = "some-other-thread"
                ro = subprocess.run(
                    [str(self._binary), "hook", "--event", "stop"],
                    input=json.dumps({"session_id": "s0", "last_assistant_message": "I will verify it tomorrow."}),
                    env=other_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(ro.returncode, 0)
                self.assertEqual(ro.stdout, "")
                self.assertEqual(len(_MockSystemOneHandler.requests_seen), 0)

                main_env = env.copy()
                main_env["T3CODE_THREAD_ID"] = tid
                rm = subprocess.run(
                    [str(self._binary), "hook", "--event", "stop"],
                    input=json.dumps({"session_id": "s1", "last_assistant_message": "I will verify it tomorrow."}),
                    env=main_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(rm.returncode, 0)
                self.assertEqual(rm.stdout, "")

                rr = subprocess.run([str(self._binary), "read", "--thread", tid], env=main_env, capture_output=True, text=True, check=False)
                self.assertEqual(rr.returncode, 0)
                recs = json.loads(rr.stdout)
                self.assertEqual(len(recs), 3)
                self.assertTrue(any(t["kind"] == "promise" and t["scope"] == "next" for rec in recs for t in rec["tags"]))

                # When the DB finalizes the exact same stop reply, capture promotes it with zero extra HTTP calls
                conn.execute(
                    "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        "a2-final",
                        tid,
                        "r3",
                        "n3",
                        "assistant",
                        0,
                        "2026-12-30T01:02:00Z",
                        "2026-12-30T01:02:00Z",
                        json.dumps({"text": "I will verify it tomorrow.", "createdBy": "assistant"}),
                    ),
                )
                conn.commit()
                req_before_promote = len(_MockSystemOneHandler.requests_seen)
                rp = subprocess.run([str(self._binary), "capture", "--thread", tid], env=main_env, capture_output=True, text=True, check=False)
                self.assertEqual(rp.returncode, 0, rp.stderr)
                sp = json.loads(rp.stdout)
                self.assertEqual(sp["promoted_messages"], 1)
                self.assertEqual(sp["tagged_messages"], 0)
                self.assertEqual(len(_MockSystemOneHandler.requests_seen), req_before_promote)
                # No orphan hook file remains (still 3 message files, not 4)
                self.assertEqual(len(list((state_dir / "passages" / "threads").rglob("*.json"))), 3)

                # Automated prompt on user hook is ignored with zero HTTP calls
                req_before_auto = len(_MockSystemOneHandler.requests_seen)
                ra = subprocess.run(
                    [str(self._binary), "hook", "--event", "user"],
                    input=json.dumps({"session_id": "s2", "prompt": "[T3 Code: scheduled task notice]"}),
                    env=main_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(ra.returncode, 0)
                self.assertEqual(ra.stdout, "")
                self.assertEqual(len(_MockSystemOneHandler.requests_seen), req_before_auto)

                # Work material is screened and never sent to external endpoint
                conn.execute(
                    "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        "u-work",
                        tid,
                        "r4",
                        "n4",
                        "user",
                        0,
                        "2026-12-30T01:03:00Z",
                        "2026-12-30T01:03:00Z",
                        json.dumps({"text": "Do not touch my work computer today.", "createdBy": "user"}),
                    ),
                )
                conn.commit()
                req_before_work = len(_MockSystemOneHandler.requests_seen)
                rw = subprocess.run([str(self._binary), "capture", "--thread", tid], env=main_env, capture_output=True, text=True, check=False)
                self.assertEqual(rw.returncode, 0, rw.stderr)
                sw = json.loads(rw.stdout)
                self.assertEqual(sw["skipped_work"], 1)
                self.assertEqual(len(_MockSystemOneHandler.requests_seen), req_before_work)

                # Fail open on HTTP 500: still exits 0 with empty stdout
                _MockSystemOneHandler.fail_mode = True
                rf = subprocess.run(
                    [str(self._binary), "hook", "--event", "stop"],
                    input=json.dumps({"session_id": "s3", "last_assistant_message": "Another secret reply."}),
                    env=main_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(rf.returncode, 0)
                self.assertEqual(rf.stdout, "")
                runs_log = (state_dir / "passages" / "runs.jsonl").read_text()
                self.assertIn('"outcome":"failed"', runs_log)
                self.assertNotIn("Another secret reply", runs_log)
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
