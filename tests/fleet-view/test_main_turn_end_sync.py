#!/usr/bin/env python3
"""Tests for workflow_clients/main_turn_end_sync.py — detached Main-only sort-on-arrival helper."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import sqlite_fixture as sf

HOOK_SCRIPT = REPO_ROOT / "dot_local/share/agent-harness/workflow_clients/main_turn_end_sync.py"


class MainTurnEndSyncTests(unittest.TestCase):
    def _setup_env(self, root: Path, *, main_tid: str = "main-1", pending_msg: bool = True):
        home = root / "home"
        cfg = home / ".config/agent-harness"
        cfg.mkdir(parents=True)
        (cfg / "owner-sign-in").write_text("sign-1\n", encoding="utf-8")
        (cfg / "private-scrub-terms").write_text("SecretCorp\n", encoding="utf-8")
        state = root / "state"
        state.mkdir()
        db_path = root / "statev2.sqlite"
        con = sf.make_db(db_path)
        sf.add_thread(con, main_tid, "p-hq", "Main", "prov-1", "2026-12-27T06:00:00Z", created_by="user")
        sf.add_thread(con, "other-lead", "p-hq", "Lead 736", "prov-1", "2026-12-27T06:00:00Z", created_by="agent")
        sf.add_message(con, main_tid, "m-1", "user", "2026-12-27T05:50:00Z", "catch me up", "user")
        if pending_msg:
            sf.add_message(con, main_tid, "m-2", "assistant", "2026-12-27T05:55:00Z", "Here is the update.", "agent")
        con.commit()
        con.close()

        # Pre-seed unread-results.json cursor at m-1 so m-2 is pending (or caught up when pending_msg=False)
        ur_state = state / "unread-results.json"
        ur_state.write_text(json.dumps({
            "version": 1, "seq": 0, "items": [], "backlog": None, "last_shown": {},
            "cursors": {main_tid: {"created_at": "2026-12-27T05:50:00Z", "message_id": "m-1", "oldest_read_at": "2026-12-20T00:00:00Z"}},
        }), encoding="utf-8")

        log_file = root / "sync-calls.jsonl"
        done_fifo = root / "sync-done.fifo"
        os.mkfifo(done_fifo)
        fake_ur = root / "fake-unread-results"
        fake_ur.write_text(
            f"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
with Path({str(log_file)!r}).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"args": sys.argv[1:], "in_sync": os.environ.get("UNREAD_RESULTS_IN_SYNC")}}) + "\\n")
try:
    fd = os.open({str(done_fifo)!r}, os.O_WRONLY | os.O_NONBLOCK)
    try:
        os.write(fd, b"1\\n")
    finally:
        os.close(fd)
except OSError:
    pass
print(json.dumps({{"added": 1, "updated": 0}}))
""",
            encoding="utf-8",
        )
        fake_ur.chmod(0o755)
        env = dict(
            os.environ,
            HOME=str(home),
            FLEET_VIEW_STATE=str(state),
            FLEET_VIEW_T3_DB=str(db_path),
            FLEET_VIEW_UNREAD_RESULTS=str(fake_ur),
            UNREAD_RESULTS_STATE=str(ur_state),
            UNREAD_RESULTS_SIGN_IN=str(cfg / "owner-sign-in"),
            UNREAD_RESULTS_NOW="2026-12-27T06:00:00Z",
            FLEET_VIEW_PLANE_ENABLED="0",
            MAIN_TURN_END_SYNC_DELAY_SECONDS="0",
        )
        env.pop("UNREAD_RESULTS_IN_SYNC", None)
        return env, state, db_path, log_file, done_fifo

    def test_non_main_thread_skips_without_calling_unread_results(self):
        with tempfile.TemporaryDirectory() as td:
            env, state, db_path, log_file, _ = self._setup_env(Path(td), pending_msg=True)
            r = subprocess.run(
                [sys.executable, str(HOOK_SCRIPT), "--thread", "other-lead", "--db", str(db_path), "--delay", "0"],
                capture_output=True, text=True, env=env, check=False,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertFalse(log_file.exists())

    def test_in_sync_guard_prevents_recursive_hook_trigger(self):
        with tempfile.TemporaryDirectory() as td:
            env, state, db_path, log_file, _ = self._setup_env(Path(td), pending_msg=True)
            env["UNREAD_RESULTS_IN_SYNC"] = "1"
            r = subprocess.run(
                [sys.executable, str(HOOK_SCRIPT), "--thread", "main-1", "--db", str(db_path)],
                capture_output=True, text=True, env=env, check=False,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertFalse(log_file.exists())

    def test_zero_pending_messages_skips_model_sync(self):
        with tempfile.TemporaryDirectory() as td:
            env, state, db_path, log_file, _ = self._setup_env(Path(td), pending_msg=False)
            r = subprocess.run(
                [sys.executable, str(HOOK_SCRIPT), "--thread", "main-1", "--db", str(db_path), "--delay", "0"],
                capture_output=True, text=True, env=env, check=False,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertFalse(log_file.exists(), "0 pending messages must skip unread-results sync completely")
            hist = [json.loads(ln) for ln in (state / "main-turn-sync.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(hist[-1]["outcome"], "skipped-no-new")

    def test_main_thread_with_pending_messages_runs_sync_with_recursion_guard(self):
        with tempfile.TemporaryDirectory() as td:
            env, state, db_path, log_file, _ = self._setup_env(Path(td), pending_msg=True)
            r = subprocess.run(
                [sys.executable, str(HOOK_SCRIPT), "--thread", "main-1", "--db", str(db_path), "--delay", "0"],
                capture_output=True, text=True, env=env, check=False,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            calls = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["args"][0], "sync")
            self.assertEqual(calls[0]["in_sync"], "1")

    def test_worker_refreshes_active_decisions_from_check_in_and_logs_timeout(self):
        """1-astra-11: worker copies current check-ins/<thread>.json decisions into plane-context-cache.json before sorting;
        1-neon-4 / 1-astra-22: sync timeout/OSError is caught and logged cleanly with action_id."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env, state, db_path, log_file, _ = self._setup_env(root, pending_msg=True)
            # Write a current check-in with Decision #1 -> AGENT-999
            (state / "check-ins").mkdir(parents=True)
            (state / "check-ins/main-1.json").write_text(json.dumps({
                "id": "chk-1", "utc": "2026-12-27T05:52:00Z", "since": None,
                "needs": [{"n": 1, "runId": "r-999", "text": "Approve rollout?", "board_keys": ["AGENT-999"]}],
            }), encoding="utf-8")
            (state / "plane-context-cache.json").write_text(json.dumps({
                "version": 1, "projects": {"AGENT": "p1"}, "items": {},
                "active_decisions": [{"n": 1, "keys": ["AGENT-OLD"], "text": "Old decision"}],
            }), encoding="utf-8")

            r = subprocess.run(
                [sys.executable, str(HOOK_SCRIPT), "--thread", "main-1", "--db", str(db_path), "--delay", "0"],
                capture_output=True, text=True, env=env, check=False,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            cache = json.loads((state / "plane-context-cache.json").read_text(encoding="utf-8"))
            self.assertEqual(cache["active_decisions"][0]["keys"], ["AGENT-999"])
            calls = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines()]
            self.assertIn("--check-in-id", calls[0]["args"])

            # 1-neon-4 / 1-astra-22: bad/missing unread-results binary logs outcome=error instead of crashing silently
            env_bad = dict(env, FLEET_VIEW_UNREAD_RESULTS=str(root / "missing-bin"))
            r_err = subprocess.run(
                [sys.executable, str(HOOK_SCRIPT), "--thread", "main-1", "--db", str(db_path), "--delay", "0"],
                capture_output=True, text=True, env=env_bad, check=False,
            )
            self.assertEqual(r_err.returncode, 0, r_err.stderr)
            hist = [json.loads(ln) for ln in (state / "main-turn-sync.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(hist[-1]["outcome"], "error")
            self.assertTrue(hist[-1].get("action_id"))

    def test_agent_check_stop_kicks_main_turn_end_sync(self):
        """1-astra-23: agent-check stop actually triggers main_turn_end_sync.py in the background for Main."""
        import select
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env, state, db_path, log_file, done_fifo = self._setup_env(root, pending_msg=True)
            env["T3CODE_THREAD_ID"] = "main-1"
            agent_check_bin = REPO_ROOT / "dot_local/bin/executable_agent-check"
            payload = json.dumps({"session_id": "main-1", "last_assistant_message": "Done."})
            fifo_fd = os.open(str(done_fifo), os.O_RDONLY | os.O_NONBLOCK)
            try:
                r = subprocess.run(
                    [sys.executable, str(agent_check_bin), "stop"],
                    input=payload, capture_output=True, text=True, env=env, check=False,
                )
                self.assertEqual(r.returncode, 0, r.stderr)
                ready, _, _ = select.select([fifo_fd], [], [], 10.0)
                self.assertTrue(ready, "agent-check stop must launch main_turn_end_sync.py")
                os.read(fifo_fd, 16)
            finally:
                os.close(fifo_fd)
            self.assertTrue(log_file.is_file(), "agent-check stop must launch main_turn_end_sync.py")
            calls = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(calls[0]["args"][0], "sync")

    def test_foreground_catchup_never_waits_for_model_and_kicks_background_sort(self):
        """2-astra-4 / 2-astra-5: default foreground fleet-view (no --since) runs --notices-only (0 model calls)
        and kicks off detached background sorting when unsynced chat exists."""
        import select
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env, state, db_path, log_file, done_fifo = self._setup_env(root, pending_msg=True)
            env["T3CODE_THREAD_ID"] = "main-1"
            workflows = Path(env["HOME"]) / ".t3/workflows"
            workflows.mkdir(parents=True)
            (workflows / "decision.ts").write_text('const MAIN_THREAD_ID = "main-1";', encoding="utf-8")
            # Real unread-results.py for foreground --notices-only + fail runner if model were ever invoked!
            fail_runner = root / "must-not-call-model.py"
            fail_runner.write_text("#!/usr/bin/env python3\nimport sys\nsys.exit(99)\n", encoding="utf-8")
            fail_runner.chmod(0o755)
            fake_gh = root / "gh"
            fake_gh.write_text("#!/bin/sh\necho '[]'\n", encoding="utf-8")
            fake_gh.chmod(0o755)
            fake_oi = root / "open-items"
            fake_oi.write_text("#!/bin/sh\necho '[]'\n", encoding="utf-8")
            fake_oi.chmod(0o755)
            state_md = root / "STATE.md"
            state_md.write_text("## Unsent FYIs\n", encoding="utf-8")
            fv_env = dict(
                env,
                PATH=f"{root}:{env.get('PATH', '')}",
                FLEET_VIEW_OPEN_ITEMS=str(fake_oi),
                FLEET_VIEW_STATE_MD=str(state_md),
                FLEET_VIEW_UNREAD_RESULTS=str(REPO_ROOT / "dot_local/bin/executable_unread-results"),
                UNREAD_RESULTS_PY=str(REPO_ROOT / "dot_local/share/agent-harness/workflow_clients/unread_results.py"),
                UNREAD_RESULTS_RUNNER=f"{sys.executable} {fail_runner}",
                UNREAD_RESULTS_MODEL="test-scout",
                UNREAD_RESULTS_SCRUB_TERMS=str(Path(env["HOME"]) / ".config/agent-harness/private-scrub-terms"),
                FLEET_VIEW_NOW="2026-12-27T06:00:00Z",
                MAIN_TURN_END_SYNC_DISABLE="1",  # isolate foreground --notices-only proof (0 model calls!)
            )
            r = subprocess.run(
                [sys.executable, str(REPO_ROOT / "dot_local/bin/executable_fleet-view"), "--no-save-shown"],
                capture_output=True, text=True, env=fv_env, check=False, timeout=20,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("sorting 1 new message in background", r.stdout)
            self.assertNotIn("unread-results sync exit", r.stdout)


if __name__ == "__main__":
    unittest.main()
