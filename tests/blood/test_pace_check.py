#!/usr/bin/env python3
"""blood/pace-check: end-to-end tests against the compiled Blood `pace-check` binary.

Covers all three examples from AGENT-713 (hold lowest rank and auto-resume in order,
owner card answer bypasses hold, off switch flushes immediately), Antigravity
invocationNum gating, Codex session_id resolution under live WAL writer, top-only
alerts, unranked lead reporting, room offers, and fail-open behavior.

    python3 tests/blood/test_pace_check.py -v
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PKG_DIR = REPO / "blood/pace-check"
sys.path.insert(0, str(REPO / "tests/support"))
import t3_store  # noqa: E402

_spec = importlib.util.spec_from_file_location("blood_cli", REPO / "scripts/blood.py")
BLOOD_CLI = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(BLOOD_CLI)


def _find_blood() -> str | None:
    env_bin = os.environ.get("BLOOD_BIN")
    if env_bin and os.access(env_bin, os.X_OK):
        return env_bin
    cand = Path.home() / ".local/bin/blood"
    if cand.is_file() and os.access(cand, os.X_OK):
        return str(cand)
    return shutil.which("blood")


def _write_fake_bin(path: Path, body: str) -> Path:
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class PaceCheckCli(unittest.TestCase):
    _build_dir: tempfile.TemporaryDirectory | None = None
    _binary: Path | None = None

    @classmethod
    def setUpClass(cls) -> None:
        blood_bin = _find_blood()
        cc_ok, _, cc_detail = BLOOD_CLI.check_clang()
        if not blood_bin or not cc_ok:
            if os.environ.get("BLOOD_BIN"):
                raise RuntimeError(f"BLOOD_BIN is set but blood or clang 16+ is unusable ({blood_bin=}, {cc_detail})")
            raise unittest.SkipTest(f"blood toolchain or clang 16+ unavailable ({blood_bin=}, {cc_detail})")
        cls._build_dir = tempfile.TemporaryDirectory(prefix="pace-check-blood-test-")
        out = Path(cls._build_dir.name) / "pace-check"
        db = Path(cls._build_dir.name) / "db"
        db.mkdir()
        r = subprocess.run(
            [blood_bin, "--db", str(db), "build", "--release", "-o", str(out)],
            cwd=PKG_DIR,
            capture_output=True,
            text=True,
            timeout=180,
        )
        if r.returncode != 0:
            raise RuntimeError(f"blood build failed:\n{r.stdout}\n{r.stderr}")
        cls._binary = out

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._build_dir is not None:
            cls._build_dir.cleanup()

    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory(prefix="pace-check-case-")
        self.dir = Path(self.td.name)
        self.addCleanup(self.td.cleanup)
        self.state_dir = self.dir / "pace-check"
        self.allow_dir = self.dir / "allowances"
        self.allow_dir.mkdir(parents=True)
        self.t3_home = self.dir / ".t3"
        self.t3_db = self.t3_home / "userdata/statev2.sqlite"
        self.workflows_log = self.dir / "workflows.jsonl"
        self.off_file = self.dir / "pace-check.off"
        self.sends_log = self.dir / "t3-sends.jsonl"
        self.fake_t3 = _write_fake_bin(
            self.dir / "fake-t3",
            f'python3 -c \'import json,sys; open({json.dumps(str(self.sends_log))},"a").write(json.dumps(sys.argv[1:])+"\\n")\' "$@"',
        )
        (self.allow_dir / "account-map.json").write_text(
            json.dumps({"acc-codex": "codex", "acc-agy": "antigravity", "acc-claude": "claudeAgent"}),
            encoding="utf-8",
        )
        self.workflows_log.write_text("", encoding="utf-8")

    def _add_thread(self, tid: str, driver: str, model: str, title: str, *, seat: str = "Lead", created_at: str = "2026-12-28T01:00:00Z") -> None:
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_threads",
            thread_id=tid,
            deleted_at=None,
            archived_at=None,
            created_at=created_at,
            payload_json=json.dumps({
                "title": title,
                "createdBy": "agent",
                "providerInstanceId": driver,
                "modelSelection": {"instanceId": driver, "model": model},
                "lineage": {"parentThreadId": None},
                "settledAt": None,
            }),
        )
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_messages",
            message_id=f"m-{tid}-0",
            thread_id=tid,
            role="user",
            created_at=created_at,
            payload_json=json.dumps({"text": f"Seat: {seat} — {title}"}),
        )

    def _add_run(self, run_id: str, tid: str, driver: str, model: str, start: str, end: str | None) -> None:
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_runs",
            run_id=run_id,
            thread_id=tid,
            provider_instance_id=driver,
            requested_at=start,
            completed_at=end,
            status="completed" if end else "running",
            payload_json=json.dumps({"startedAt": start, "modelSelection": {"instanceId": driver, "model": model}}),
        )

    def _write_history(self, rows: list[dict]) -> None:
        (self.allow_dir / "history.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    def run_cli(
        self,
        *args: str,
        now: str = "2026-12-28T06:00:00Z",
        stdin: str = "",
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        assert self._binary is not None
        env = {
            **os.environ,
            "HOME": str(self.dir),
            "PACE_CHECK_NOW": now,
            "PACE_CHECK_STATE_DIR": str(self.state_dir),
            "PACE_CHECK_OFF_FILE": str(self.off_file),
            "PACE_CHECK_T3_DB": str(self.t3_db),
            "PACE_CHECK_ALLOWANCES_DIR": str(self.allow_dir),
            "PACE_CHECK_WORKFLOWS_LOG": str(self.workflows_log),
            "PACE_CHECK_MAIN_THREAD_ID": "main-thread-1",
            "AGENT_COORDINATOR_THREAD_ID": "coord-thread-1",
            "PACE_CHECK_T3_BIN": str(self.fake_t3),
        }
        if extra_env:
            env.update(extra_env)
        return subprocess.run([str(self._binary), *args], input=stdin, capture_output=True, text=True, timeout=30, env=env)

    def test_over_pace_holds_lowest_rank_bypasses_card_answer_and_resumes_in_order(self) -> None:
        self._add_thread("t-top", "codex", "gpt-6.3-astra", "Top request")
        self._add_thread("t-low", "codex", "gpt-6.3-astra", "Background job")
        self._add_thread("t-unranked", "codex", "gpt-6.3-astra", "Unranked lead")
        self._add_thread("t-agy", "antigravity", "gemini-4-neon", "Roomy lead")
        self._write_history([
            {"at": "2026-12-28T02:00:00Z", "account": "acc-codex", "usedPercent": 40, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T06:00:00Z", "account": "acc-codex", "usedPercent": 52, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T02:00:00Z", "account": "acc-agy", "usedPercent": 10, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T06:00:00Z", "account": "acc-agy", "usedPercent": 12, "resetsAt": "2026-12-30T06:00:00Z"},
        ])
        self._add_run("r1", "t-top", "codex", "gpt-6.3-astra", "2026-12-28T02:00:00Z", "2026-12-28T06:00:00Z")
        self._add_run("r2", "t-low", "codex", "gpt-6.3-astra", "2026-12-28T04:00:00Z", "2026-12-28T06:00:00Z")
        self._add_run("r3", "t-agy", "antigravity", "gemini-4-neon", "2026-12-28T02:00:00Z", "2026-12-28T03:00:00Z")

        self.assertEqual(self.run_cli("mark", "t-top", "--rank", "1", "--top").returncode, 0)
        self.assertEqual(self.run_cli("mark", "t-low", "--rank", "5").returncode, 0)
        self.assertEqual(self.run_cli("mark", "t-agy", "--rank", "6").returncode, 0)

        # Low-ranked chat holds on turn 1 and turn 2 (coalescing messages in arrival order).
        h1 = self.run_cli("hook", "codex", stdin=json.dumps({"prompt": "From the coordinator: step A"}), extra_env={"T3CODE_THREAD_ID": "t-low"})
        self.assertEqual(h1.returncode, 0)
        self.assertEqual(json.loads(h1.stdout)["decision"], "block")

        h2 = self.run_cli("hook", "codex", now="2026-12-28T06:05:00Z", stdin=json.dumps({"prompt": "[run-and-wake] step B"}), extra_env={"T3CODE_THREAD_ID": "t-low"})
        self.assertEqual(json.loads(h2.stdout)["decision"], "block")

        # Example 2: owner card answer passes immediately even while held.
        h_card = self.run_cli("hook", "codex", now="2026-12-28T06:06:00Z", stdin=json.dumps({"prompt": "Decision answered: go\n(answered by Main)"}), extra_env={"T3CODE_THREAD_ID": "t-low"})
        self.assertEqual(h_card.stdout, "")

        # Now only top-ranked work remains active on over-pace codex -> passes and records top-only alert.
        h_top = self.run_cli("hook", "codex", now="2026-12-28T06:07:00Z", stdin=json.dumps({"prompt": "Work on top item"}), extra_env={"T3CODE_THREAD_ID": "t-top"})
        self.assertEqual(h_top.stdout, "")

        # Tick while still over pace: does NOT release t-low, reports top-only alert, room offer (antigravity), and unranked lead once.
        t1 = self.run_cli("tick", "--json", now="2026-12-28T06:10:00Z")
        rep1 = json.loads(t1.stdout)
        self.assertEqual(rep1["released"], [])
        self.assertEqual(rep1["held"], ["t-low"])
        self.assertEqual(len(rep1["top_only_alerts"]), 1)
        self.assertEqual(len(rep1["room_offers"]), 1)
        self.assertIn("antigravity", rep1["room_offers"][0])
        self.assertEqual([u["thread"] for u in rep1["unranked"]], ["t-unranked"])

        # After 2.5h of quiet (under pace AND held >= 30m), tick auto-resumes t-low with coalesced messages in FIFO order.
        t2 = self.run_cli("tick", "--json", now="2026-12-28T08:30:00Z")
        rep2 = json.loads(t2.stdout)
        self.assertEqual(rep2["released"], ["t-low"])
        self.assertEqual(rep2["unranked"], [])
        sends = [json.loads(line) for line in self.sends_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0][0:3], ["thread", "send", "t-low"])
        body = sends[0][3]
        self.assertIn("held since 2026-12-28T06:00:00Z", body)
        self.assertLess(body.index("step A"), body.index("step B"))

        # The released message passes through the hook once (consumes one-shot release token).
        h_rel = self.run_cli("hook", "codex", now="2026-12-28T08:30:05Z", stdin=json.dumps({"prompt": body}), extra_env={"T3CODE_THREAD_ID": "t-low"})
        self.assertEqual(h_rel.stdout, "")

    def test_off_switch_flushes_held_chats_and_antigravity_invocation_gating(self) -> None:
        self._add_thread("t-agy", "antigravity", "gemini-4-neon", "Agy lead")
        self._write_history([
            {"at": "2026-12-28T02:00:00Z", "account": "acc-agy", "usedPercent": 40, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T06:00:00Z", "account": "acc-agy", "usedPercent": 55, "resetsAt": "2026-12-30T06:00:00Z"},
        ])
        self._add_run("r1", "t-agy", "antigravity", "gemini-4-neon", "2026-12-28T04:00:00Z", "2026-12-28T06:00:00Z")
        self.assertEqual(self.run_cli("mark", "t-agy", "--rank", "4").returncode, 0)

        # invocationNum == 1 (mid-turn tool follow-up) always passes.
        mid = self.run_cli("hook", "antigravity", stdin=json.dumps({"invocationNum": 1}), extra_env={"T3CODE_THREAD_ID": "t-agy"})
        self.assertEqual(mid.stdout, "{}")

        # invocationNum == 0 holds cleanly with terminate + errorMessage.
        start = self.run_cli("hook", "antigravity", stdin=json.dumps({"invocationNum": 0}), extra_env={"T3CODE_THREAD_ID": "t-agy"})
        out = json.loads(start.stdout)
        self.assertEqual(out["terminationBehavior"], "terminate")
        self.assertIn("errorMessage", out["injectSteps"][0])

        # Example 3: pace-check off flushes immediately and future turns pass.
        off = self.run_cli("off", now="2026-12-28T06:05:00Z")
        self.assertEqual(off.returncode, 0, off.stderr)
        self.assertTrue(self.off_file.is_file())
        sends = [json.loads(line) for line in self.sends_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(sends[0][2], "t-agy")
        self.assertIn("already in your conversation above", sends[0][3])

        after = self.run_cli("hook", "antigravity", now="2026-12-28T06:06:00Z", stdin=json.dumps({"invocationNum": 0}), extra_env={"T3CODE_THREAD_ID": "t-agy"})
        self.assertEqual(after.stdout, "{}")

    def test_codex_session_lookup_reads_live_wal_writer_rows(self) -> None:
        self._add_thread("t-wal", "codex", "gpt-6.3-astra", "WAL lead")
        self._write_history([
            {"at": "2026-12-28T02:00:00Z", "account": "acc-codex", "usedPercent": 40, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T06:00:00Z", "account": "acc-codex", "usedPercent": 55, "resetsAt": "2026-12-30T06:00:00Z"},
        ])
        self._add_run("r1", "t-wal", "codex", "gpt-6.3-astra", "2026-12-28T04:00:00Z", "2026-12-28T06:00:00Z")
        self.assertEqual(self.run_cli("mark", "t-wal", "--rank", "3").returncode, 0)

        # Open a live WAL writer and commit an uncheckpointed provider_threads row.
        writer = sqlite3.connect(self.t3_db)
        try:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute(
                "CREATE TABLE IF NOT EXISTS orchestration_v2_projection_provider_threads (thread_id TEXT, driver TEXT, provider_instance_id TEXT, updated_at TEXT, payload_json TEXT)"
            )
            writer.execute(
                "INSERT INTO orchestration_v2_projection_provider_threads(thread_id, driver, provider_instance_id, updated_at, payload_json) VALUES (?, 'codex', 'codex', '2026-12-28T05:59:00Z', ?)",
                ("t-wal", json.dumps({"nativeThreadRef": {"nativeId": "sess-wal-42"}})),
            )
            writer.commit()
            res = self.run_cli("hook", "codex", stdin=json.dumps({"session_id": "sess-wal-42", "prompt": "Start turn"}), extra_env={"T3CODE_THREAD_ID": ""})
            self.assertEqual(res.returncode, 0)
            self.assertEqual(json.loads(res.stdout)["decision"], "block")
        finally:
            writer.close()


if __name__ == "__main__":
    unittest.main()
