#!/usr/bin/env python3
"""blood/passages: end-to-end tests of compiled binary, WAL-safe SQLite capture, loopback System One, and record-only hook."""
from __future__ import annotations

import http.server
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from blood_toolchain import require_compiler

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
import t3_store  # noqa: E402

MSG_TABLE = "orchestration_v2_projection_messages"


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


def _msg_row(mid: str, tid: str, run_id: str, role: str, ts: str, text: str, created_by: str) -> dict:
    return dict(
        message_id=mid,
        thread_id=tid,
        run_id=run_id,
        node_id="n1",
        role=role,
        streaming=0,
        created_at=ts,
        updated_at=ts,
        payload_json=json.dumps({"text": text, "createdBy": created_by}),
    )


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
            t3_home = root / "t3"
            state_dir = root / "state"
            tid = "thread-wal-test"
            t3_store.add(t3_home, MSG_TABLE, **_msg_row("a1", tid, "r1", "assistant", "2026-12-30T01:00:00Z", "1. Run the nightly backup?", "assistant"))
            t3_store.add(t3_home, MSG_TABLE, **_msg_row("u-auto", tid, "r1b", "user", "2026-12-30T01:00:30Z", "automated notice", "agent"))
            with t3_store.wal_writer(t3_home, MSG_TABLE, **_msg_row("u1", tid, "r2", "user", "2026-12-30T01:01:00Z", "1 yes", "user")):
                db_path = t3_home / "userdata" / "statev2.sqlite"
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
            t3_store.add(
                t3_home,
                MSG_TABLE,
                **_msg_row("message:mcp:client%3Avoice-client-99:thread-send:v1", tid, "r-voice", "user", "2026-12-30T01:02:00Z", "1 yes", "agent"),
            )
            rv = subprocess.run([str(self._binary), "capture", "--thread", tid], env=voice_env, capture_output=True, text=True, check=False)
            self.assertEqual(rv.returncode, 0, rv.stderr)
            sv = json.loads(rv.stdout)
            self.assertEqual(sv["tagged_messages"], 1)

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

    def test_hook_tags_stop_reply_ignores_other_threads_and_fails_open(self) -> None:
        assert self._binary is not None
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            t3_home = root / "t3"
            state_dir = root / "state"
            tid = "thread-main-hook"
            t3_store.add(t3_home, MSG_TABLE, **_msg_row("a1", tid, "r1", "assistant", "2026-12-30T01:00:00Z", "1. Run the nightly backup?", "assistant"))
            t3_store.add(t3_home, MSG_TABLE, **_msg_row("u1", tid, "r2", "user", "2026-12-30T01:01:00Z", "1 yes", "user"))
            db_path = t3_home / "userdata" / "statev2.sqlite"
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
            # Stop hook tags only the single current Stop reply (not the 2-message backlog)
            self.assertEqual(len(recs), 1)
            self.assertTrue(any(t["kind"] == "promise" and t["scope"] == "next" for rec in recs for t in rec["tags"]))

            # When the DB finalizes the exact same stop reply, capture promotes it (recomputing tag_id via resolve) with 0 calls for a2-final
            t3_store.add(t3_home, MSG_TABLE, **_msg_row("a2-final", tid, "r3", "assistant", "2026-12-30T01:02:00Z", "I will verify it tomorrow.", "assistant"))
            rp = subprocess.run([str(self._binary), "capture", "--thread", tid], env=main_env, capture_output=True, text=True, check=False)
            self.assertEqual(rp.returncode, 0, rp.stderr)
            sp = json.loads(rp.stdout)
            self.assertEqual(sp["promoted_messages"], 1)
            self.assertEqual(sp["tagged_messages"], 2)
            self.assertEqual(len(list((state_dir / "passages" / "threads").rglob("*.json"))), 3)

            # Tab-separated private terms file screens protected terms (zero HTTP calls)
            terms_file = root / "terms"
            terms_file.write_text("# local private terms\nwork_proj\tOmegaProject\n", encoding="utf-8")
            work_env = main_env.copy()
            work_env["PASSAGES_WORK_TERMS_FILE"] = str(terms_file)
            t3_store.add(t3_home, MSG_TABLE, **_msg_row("u-work", tid, "r4", "user", "2026-12-30T01:03:00Z", "Status of OmegaProject please.", "user"))
            req_before_work = len(_MockSystemOneHandler.requests_seen)
            rw = subprocess.run([str(self._binary), "capture", "--thread", tid], env=work_env, capture_output=True, text=True, check=False)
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

    def test_claude_settings_render_gates_passages_and_preserves_custom_hooks(self) -> None:
        chezmoi = subprocess.run(["which", "chezmoi"], capture_output=True, text=True, check=False).stdout.strip()
        if not chezmoi:
            self.skipTest("chezmoi not installed")
        tmpl = (REPO / "dot_claude/modify_settings.json.tmpl").read_text(encoding="utf-8")
        start = {
            "hooks": {
                "SessionStart": [{"hooks": [{"type": "command", "command": "$HOME/.local/bin/passages-report"}]}],
            }
        }
        for profile in ("personal", "axon-work-computer"):
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as td:
                cfg = Path(td) / "chezmoi.toml"
                cfg.write_text(f'[data]\nprofile = "{profile}"\n', encoding="utf-8")
                rend = subprocess.run(
                    [chezmoi, "execute-template", "--source", str(REPO), "--config", str(cfg)],
                    input=tmpl,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(rend.returncode, 0, rend.stderr)
                ran = subprocess.run(
                    ["sh", "-c", rend.stdout],
                    input=json.dumps(start),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(ran.returncode, 0, ran.stderr)
                out = json.loads(ran.stdout)
                # Custom SessionStart hook with bin/passages-report always survives
                ss_cmds = [h.get("command", "") for g in out.get("hooks", {}).get("SessionStart", []) for h in g.get("hooks", [])]
                self.assertIn("$HOME/.local/bin/passages-report", ss_cmds)
                stop_cmds = [h.get("command", "") for g in out.get("hooks", {}).get("Stop", []) for h in g.get("hooks", [])]
                user_cmds = [h.get("command", "") for g in out.get("hooks", {}).get("UserPromptSubmit", []) for h in g.get("hooks", [])]
                if profile == "personal":
                    self.assertTrue(any("bin/passages" in c and "hook --event stop" in c for c in stop_cmds))
                    self.assertTrue(any("bin/passages" in c and "hook --event user" in c for c in user_cmds))
                    # Re-applying is idempotent (no duplicate passages hooks)
                    ran2 = subprocess.run(["sh", "-c", rend.stdout], input=ran.stdout, capture_output=True, text=True, check=False)
                    self.assertEqual(ran2.returncode, 0, ran2.stderr)
                    self.assertEqual(json.loads(ran2.stdout), out)
                else:
                    self.assertFalse(any("bin/passages" in c for c in stop_cmds))
                    self.assertFalse(any("bin/passages" in c for c in user_cmds))


if __name__ == "__main__":
    unittest.main()
