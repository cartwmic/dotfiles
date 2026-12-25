#!/usr/bin/env python3
"""blood/lead-next: end-to-end CLI tests against the compiled Blood `lead-next` binary.

Runs against the compiled binary when Blood + Clang 16+ are available (the CI `blood` job and personal machines).

    python3 tests/blood/test_lead_next.py
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PKG_DIR = REPO / "blood/lead-next"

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


class LeadNextCli(unittest.TestCase):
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
        cls._build_dir = tempfile.TemporaryDirectory(prefix="lead-next-blood-test-")
        out = Path(cls._build_dir.name) / "lead-next"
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
        self.td = tempfile.TemporaryDirectory(prefix="lead-next-case-")
        self.dir = Path(self.td.name)
        self.addCleanup(self.td.cleanup)
        self.state_dir = self.dir / "agent-ops"
        self.state_dir.mkdir()
        self.seat_models = self.dir / "seat-models.json"
        self.workflows_log = self.state_dir / "workflows.jsonl"
        self.log_path = self.state_dir / "lead-next.jsonl"
        self.t3_db = self.dir / "statev2.sqlite"
        self.plane_file = self.dir / "plane.json"
        self.open_items_file = self.dir / "open-items.json"

        self.seat_models.write_text(json.dumps({
            "version": 1,
            "lead_rotation": [
                {"name": "opus", "label": "Opus 5.6 low", "instanceId": "claudeAgent", "model": "claude-opus-5-6", "tags": ["hard-build"]},
                {"name": "neon", "label": "Gemini 4 Neon high", "instanceId": "antigravity", "model": "gemini-4-neon"},
                {"name": "astra", "label": "GPT 6.3 Astra medium", "instanceId": "codex", "model": "gpt-6.3-astra"},
            ],
        }), encoding="utf-8")
        self.plane_file.write_text("[]", encoding="utf-8")
        self.open_items_file.write_text("[]", encoding="utf-8")
        self.plane_bin = _write_fake_bin(self.dir / "fake-plane-item", f'cat "{self.plane_file}"')
        self.open_items_bin = _write_fake_bin(self.dir / "fake-open-items", f'cat "{self.open_items_file}"')
        self._init_db()

    def _init_db(self) -> None:
        conn = sqlite3.connect(self.t3_db)
        conn.execute("""
            CREATE TABLE orchestration_v2_projection_threads (
                thread_id TEXT,
                deleted_at TEXT,
                archived_at TEXT,
                created_at TEXT,
                payload_json TEXT
            )
        """)
        conn.commit()
        conn.close()

    def _add_thread(self, tid: str, driver: str, created_at: str, settled_at: str | None = None, parent: str | None = None) -> None:
        payload = {
            "createdBy": "agent",
            "providerInstanceId": driver,
            "modelSelection": {"instanceId": driver},
            "lineage": {"parentThreadId": parent},
            "settledAt": settled_at,
        }
        conn = sqlite3.connect(self.t3_db)
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?, NULL, NULL, ?, ?)",
            (tid, created_at, json.dumps(payload)),
        )
        conn.commit()
        conn.close()

    def _write_allowances(self, scan_utc: str, rows: list[dict], *, pad_bytes: int = 0) -> None:
        lines: list[str] = []
        if pad_bytes > 0:
            filler = json.dumps({"utc": "2026-12-20T00:00:00Z", "action": "scan", "detail": "x" * 1000})
            count = (pad_bytes // len(filler)) + 1
            lines.extend([filler] * count)
        lines.append(json.dumps({
            "utc": scan_utc,
            "checkedAt": scan_utc,
            "workflow": "watchdog-hourly",
            "action": "allowances",
            "outcome": "ok",
            "allowances": rows,
        }))
        self.workflows_log.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def run_cli(self, *args: str, now: str = "2026-12-25T07:05:00Z", extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        assert self._binary is not None
        env = dict(os.environ)
        env.update({
            "HOME": str(self.dir),
            "LEAD_NEXT_NOW": now,
            "LEAD_NEXT_STATE_DIR": str(self.state_dir),
            "LEAD_NEXT_LOG": str(self.log_path),
            "LEAD_NEXT_PLANE_BIN": str(self.plane_bin),
            "LEAD_NEXT_OPEN_ITEMS_BIN": str(self.open_items_bin),
            "LEAD_NEXT_WORKFLOWS_LOG": str(self.workflows_log),
            "LEAD_NEXT_T3_DB": str(self.t3_db),
            "SEAT_MODELS_PATH": str(self.seat_models),
        })
        if extra_env:
            env.update(extra_env)
        return subprocess.run([str(self._binary), *args], capture_output=True, text=True, timeout=30, env=env)

    def _log_rows(self) -> list[dict]:
        return [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_end_to_end_ranking_owner_waits_tail_read_and_action_log_privacy(self) -> None:
        self.plane_file.write_text(json.dumps([
            {"key": "AGENT-650", "title": "Secret owner-wait title", "priority": "urgent", "target_date": "2026-12-25", "start_date": None, "labels": [], "created_at": "2026-12-23T01:00:00Z"},
            {"key": "AGENT-623", "title": "Secret deadline title", "priority": "medium", "target_date": "2026-12-28", "start_date": None, "labels": [], "created_at": "2026-12-24T23:50:00Z"},
            {"key": "AGENT-699", "title": "Future item", "priority": "urgent", "target_date": "2026-12-26", "start_date": "2026-12-30", "labels": [], "created_at": "2026-12-20T01:00:00Z"},
        ]), encoding="utf-8")
        self.open_items_file.write_text(json.dumps([
            {"kind": "card", "item": "agent-650", "mover": "card"},
        ]), encoding="utf-8")
        # Pad workflows.jsonl beyond 2 MiB to prove tail-reading skips leading bytes safely.
        self._write_allowances("2026-12-25T06:58:00Z", [
            {"name": "Claude weekly allowance", "key": "kc", "driver": "claudeAgent", "kind": "weekly", "scope": "", "state": "ok", "left": 16.0, "headroomPerHour": 0.23, "mayUsePerHour": 0.84, "sessionLeft": 80.0, "resetsAt": "2026-12-26T02:00:00Z", "ageMinutes": 2},
            {"name": "Antigravity weekly allowance", "key": "kg", "driver": "antigravity", "kind": "weekly", "scope": "", "state": "ok", "left": 54.4, "headroomPerHour": 0.74, "mayUsePerHour": 1.39, "sessionLeft": 50.0, "resetsAt": "2026-12-26T22:04:19Z", "ageMinutes": 2},
            {"name": "Codex weekly allowance", "key": "kx", "driver": "codex", "kind": "weekly", "scope": "", "state": "low", "left": 13.0, "headroomPerHour": -3.94, "mayUsePerHour": 0.33, "sessionLeft": 90.0, "resetsAt": "2026-12-26T22:21:07Z", "ageMinutes": 2},
        ], pad_bytes=2_300_000)

        r_json = self.run_cli("--json")
        self.assertEqual(r_json.returncode, 0, r_json.stderr)
        data = json.loads(r_json.stdout)
        self.assertEqual(data["pick"]["item"]["key"], "AGENT-623")
        self.assertEqual(data["pick"]["model"]["name"], "neon")
        self.assertEqual(data["ownerWaitCount"], 1)
        self.assertEqual([w["key"] for w in data["waiting"]], ["AGENT-623"])

        r_text = self.run_cli()
        self.assertEqual(r_text.returncode, 0, r_text.stderr)
        self.assertIn("Pick AGENT-623 on neon (+0.74 pts/h)", r_text.stdout)

        rows = self._log_rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual([r["format"] for r in rows], ["json", "text"])
        self.assertEqual(len({r["action_id"] for r in rows}), 2)
        self.assertEqual(rows[0]["pick_item"], "AGENT-623")
        self.assertEqual(rows[0]["pick_model"], "neon")
        self.assertNotIn("Secret", self.log_path.read_text(encoding="utf-8"))

    def test_anti_stampede_reads_live_sqlite_provider_instance_id_and_allows_replacement(self) -> None:
        self.plane_file.write_text(json.dumps([
            {"key": "AGENT-701", "title": "Work 1", "priority": "medium", "target_date": None, "start_date": None, "labels": [], "created_at": "2026-12-24T01:00:00Z"},
        ]), encoding="utf-8")
        self._write_allowances("2026-12-25T06:58:00Z", [
            {"name": "Claude weekly allowance", "key": "kc", "driver": "claudeAgent", "kind": "weekly", "scope": "", "state": "ok", "left": 40.0, "headroomPerHour": 0.40, "mayUsePerHour": 0.90, "sessionLeft": 80.0, "resetsAt": "2026-12-26T02:00:00Z", "ageMinutes": 2},
            {"name": "Antigravity weekly allowance", "key": "kg", "driver": "antigravity", "kind": "weekly", "scope": "", "state": "ok", "left": 60.0, "headroomPerHour": 1.10, "mayUsePerHour": 1.50, "sessionLeft": 80.0, "resetsAt": "2026-12-26T22:04:19Z", "ageMinutes": 2},
        ])
        # One net-new antigravity lead started after 06:58Z -> holds antigravity, picks opus instead.
        self._add_thread("mcp:launch:new-agy", "antigravity", "2026-12-25T07:01:00Z", settled_at=None)
        r1 = self.run_cli("--json")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        d1 = json.loads(r1.stdout)
        self.assertEqual(d1["pick"]["model"]["name"], "opus")
        neon_status = [m for m in d1["models"] if m["name"] == "neon"][0]
        self.assertFalse(neon_status["eligible"])
        self.assertIn("pending next reading", neon_status["reason"])

        # Once an older antigravity lead settles after 06:58Z (1-for-1 replacement: net_new = 0), antigravity unlocks.
        self._add_thread("mcp:launch:old-agy", "antigravity", "2026-12-25T05:00:00Z", settled_at="2026-12-25T07:03:00Z")
        r2 = self.run_cli("--json")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(json.loads(r2.stdout)["pick"]["model"]["name"], "neon")

    def test_hard_build_head_of_line_passing_and_stale_or_reset_allowances(self) -> None:
        self.plane_file.write_text(json.dumps([
            {"key": "AGENT-800", "title": "Hard task", "priority": "urgent", "target_date": None, "start_date": None, "labels": ["hard-build"], "created_at": "2026-12-24T01:00:00Z"},
            {"key": "AGENT-801", "title": "Normal task", "priority": "medium", "target_date": None, "start_date": None, "labels": [], "created_at": "2026-12-24T02:00:00Z"},
        ]), encoding="utf-8")
        # Scan at 06:00Z, now 07:05Z (65m old): Claude has ageMinutes=60 -> total age 125m (>2h stale); Codex already reset at 06:30Z; Neon fresh (+0.74).
        self._write_allowances("2026-12-25T06:00:00Z", [
            {"name": "Claude weekly allowance", "key": "kc", "driver": "claudeAgent", "kind": "weekly", "scope": "", "state": "ok", "left": 40.0, "headroomPerHour": 0.90, "mayUsePerHour": 1.00, "sessionLeft": 80.0, "resetsAt": "2026-12-26T02:00:00Z", "ageMinutes": 60},
            {"name": "Antigravity weekly allowance", "key": "kg", "driver": "antigravity", "kind": "weekly", "scope": "", "state": "ok", "left": 54.4, "headroomPerHour": 0.74, "mayUsePerHour": 1.39, "sessionLeft": 50.0, "resetsAt": "2026-12-26T22:04:19Z", "ageMinutes": 5},
            {"name": "Codex weekly allowance", "key": "kx", "driver": "codex", "kind": "weekly", "scope": "", "state": "ok", "left": 50.0, "headroomPerHour": 1.50, "mayUsePerHour": 1.50, "sessionLeft": 90.0, "resetsAt": "2026-12-25T06:30:00Z", "ageMinutes": 0},
        ])
        r = self.run_cli("--json", now="2026-12-25T07:05:00Z")
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertEqual(data["pick"]["item"]["key"], "AGENT-801")
        self.assertEqual(data["pick"]["model"]["name"], "neon")
        self.assertEqual([s["key"] for s in data["skipped"]], ["AGENT-800"])

    def test_fails_closed_when_sqlite_or_args_fail_and_logs_error(self) -> None:
        self._write_allowances("2026-12-25T06:58:00Z", [
            {"name": "Antigravity weekly allowance", "key": "kg", "driver": "antigravity", "kind": "weekly", "scope": "", "state": "ok", "left": 54.4, "headroomPerHour": 0.74, "mayUsePerHour": 1.39, "sessionLeft": 50.0, "resetsAt": "2026-12-26T22:04:19Z", "ageMinutes": 2},
        ])
        bad_sqlite = _write_fake_bin(self.dir / "bad-sqlite", "echo 'database locked' >&2; exit 5")
        r_err = self.run_cli("--json", extra_env={"LEAD_NEXT_SQLITE_BIN": str(bad_sqlite)})
        self.assertEqual(r_err.returncode, 1)
        self.assertIn("database locked", r_err.stderr)

        r_usage = self.run_cli("--json", "--unknown-flag")
        self.assertEqual(r_usage.returncode, 2)

        rows = self._log_rows()
        self.assertEqual([r["outcome"] for r in rows], ["error", "usage-error"])
        self.assertEqual([r["format"] for r in rows], ["json", "json"])
        self.assertEqual(len({r["action_id"] for r in rows}), 2)


if __name__ == "__main__":
    unittest.main()
