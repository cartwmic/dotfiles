#!/usr/bin/env python3
"""blood/lead-next: end-to-end CLI tests against the compiled Blood `lead-next` binary.

    python3 tests/blood/test_lead_next.py
"""
from __future__ import annotations

import datetime
import hashlib
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PKG_DIR = REPO / "blood/lead-next"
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
        self.t3_home = self.dir / ".t3"
        self.t3_db = self.t3_home / "userdata/statev2.sqlite"
        self.plane_file = self.dir / "plane.json"
        self.open_items_file = self.dir / "open-items.json"

        self.seat_models.write_text(json.dumps({
            "version": 1,
            "lead": {"label": "Sonnet 5.5", "instanceId": "claudeAgent", "model": "claude-sonnet-5-5", "options": []},
            "reviewers": [
                {"name": "opus", "label": "Opus 5.6 low", "instanceId": "claudeAgent", "model": "claude-opus-5-6"},
                {"name": "neon", "label": "Gemini 4 Neon high", "instanceId": "antigravity", "model": "gemini-4-neon"},
                {"name": "astra", "label": "GPT 6.3 Astra medium", "instanceId": "codex", "model": "gpt-6.3-astra"},
            ],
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

    def _add_thread(self, tid: str, driver: str, created_at: str, settled_at: str | None = None, seat: str = "Lead", title: str = "") -> None:
        payload = {
            "createdBy": "agent", "title": title,
            "providerInstanceId": driver,
            "modelSelection": {"instanceId": driver},
            "lineage": {"parentThreadId": None},
            "settledAt": settled_at,
        }
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_threads",
            thread_id=tid,
            deleted_at=None,
            archived_at=None,
            created_at=created_at,
            payload_json=json.dumps(payload),
        )
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_messages",
            message_id=f"m-{tid}",
            thread_id=tid,
            role="user",
            created_at=created_at,
            payload_json=json.dumps({"text": f"Seat: {seat} — task"}),
        )

    def _write_allowances(self, scan_utc: str, rows: list[dict], *, pad_bytes: int = 0) -> None:
        lines: list[str] = []
        if pad_bytes > 0:
            filler = json.dumps({"utc": "2026-12-20T00:00:00Z", "action": "scan", "detail": "x" * 1000})
            lines.extend([filler] * ((pad_bytes // len(filler)) + 1))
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
            "TZ": "UTC",
            "LEAD_NEXT_NOW": now,
            "LEAD_NEXT_STATE_DIR": str(self.state_dir),
            "LEAD_NEXT_LOG": str(self.log_path),
            "LEAD_NEXT_PLANE_BIN": str(self.plane_bin),
            "LEAD_NEXT_OPEN_ITEMS_BIN": str(self.open_items_bin),
            "LEAD_NEXT_WORKFLOWS_LOG": str(self.workflows_log),
            "SEAT_MODELS_PATH": str(self.seat_models),
        })
        if extra_env:
            env.update(extra_env)
        return subprocess.run([str(self._binary), *args], capture_output=True, text=True, timeout=30, env=env)

    def _log_rows(self) -> list[dict]:
        return [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_start_launches_directly_and_records_rank(self) -> None:
        brief = self.dir / "brief.md"
        brief.write_text("Seat: Lead\nBuild the fix.\n", encoding="utf-8")
        started_log = self.dir / "t3-started.txt"
        marked_log = self.dir / "pace-marked.txt"
        fake_t3 = _write_fake_bin(self.dir / "fake-t3", f"""
case "$1 $2" in
  "thread show") echo '{{"thread":{{"projectId":"proj-1"}}}}' ;;
  "thread start") printf '%s\n' "$@" > "{started_log}"; echo '{{"threadId":"mcp:launch:new-lead"}}' ;;
  *) exit 11 ;;
esac
""")
        fake_pace = _write_fake_bin(self.dir / "fake-pace", f'printf "%s\\n" "$@" > "{marked_log}"')
        self._write_allowances("2026-12-25T06:58:00Z", [
            {"driver": "antigravity", "key": "kg", "kind": "weekly", "scope": "", "state": "ok", "left": 80.0, "headroomPerHour": 1.2, "mayUsePerHour": 1.5, "sessionLeft": 80.0, "resetsAt": "2026-12-26T22:00:00Z", "ageMinutes": 2},
        ])
        res = self.run_cli(
            "--start", "AGENT-713", str(brief), "--rank", "2", "--top",
            extra_env={
                "T3CODE_THREAD_ID": "mcp:coord-1",
                "LEAD_NEXT_T3_BIN": str(fake_t3),
                "LEAD_NEXT_PACE_CHECK_BIN": str(fake_pace),
            },
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), "Started mcp:launch:new-lead")
        self.assertIn("antigravity", started_log.read_text(encoding="utf-8"))
        self.assertIn("Board item: AGENT-713", started_log.read_text(encoding="utf-8"))
        self.assertEqual(marked_log.read_text(encoding="utf-8").splitlines(), ["mark", "mcp:launch:new-lead", "--rank", "2", "--top"])

    def test_review_picker_refuses_unsustainable_family_when_another_pair_fits(self) -> None:
        shutil.copy(REPO / "tests/seat-models/fixtures/seat-models.json", self.seat_models)
        now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0) - datetime.timedelta(minutes=20)
        at = lambda m: (now + datetime.timedelta(minutes=m)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        meters = self.dir / "steward-checks/allowances"
        meters.mkdir(parents=True)
        readings, accounts = [], []
        for driver, prev_u, cur_u in [("codex", 10, 40), ("claudeAgent", 10, 11), ("antigravity", 10, 11)]:
            key = hashlib.sha256(f"{driver}\nexample\nweekly\n".encode()).hexdigest()[:16]
            readings.append(dict(at=at(-120), account=key, usedPercent=prev_u, resetsAt=at(48 * 60)))
            readings.append(dict(at=at(0), account=key, usedPercent=cur_u, resetsAt=at(48 * 60)))
            accounts.append(dict(driver=driver, id="example", limits=dict(checkedAt=at(0), windows=[
                dict(kind="weekly", label="Weekly", usedPercent=cur_u, resetsAt=at(48 * 60))])))
            self._add_thread(driver, driver, at(-120), at(0))
            t3_store.add(self.t3_home, "orchestration_v2_projection_runs", run_id=driver, thread_id=driver,
                         provider_instance_id=driver, requested_at=at(-120), completed_at=at(0),
                         status="completed", payload_json=json.dumps(dict(startedAt=at(-120))))
        (meters / "history.jsonl").write_text("".join(json.dumps(r) + "\n" for r in readings))
        (self.dir / "limits").write_text(json.dumps(dict(accounts=accounts)))
        (self.dir / ".local/bin").mkdir(parents=True, exist_ok=True)
        _write_fake_bin(self.dir / ".local/bin/t3", 'cat "$HOME/limits"')
        t3_store.add(self.t3_home, "workflow_runs", run_id="rev-737", workflow="review",
                     started_at=at(-1), status="running", input_json=json.dumps({"repo": "test", "pr": 1, "notifyThreadId": "antigravity"}))
        t3_store.add(self.t3_home, "workflow_steps", run_id="other", kind="agent", name="review-test", thread_id="codex", turn_id="codex")
        policy = self.dir / "seats.json"
        policy.write_text(json.dumps(dict(json.loads((REPO / "dot_local/share/agent-harness/seats/seats.json").read_text()), review_rule=None)))
        env = {
            **os.environ,
            "HOME": str(self.dir),
            "XDG_STATE_HOME": str(self.dir),
            "SEAT_MODELS_PATH": str(self.seat_models),
            "SEATS_POLICY_PATH": str(policy),
        }
        r = subprocess.run(
            ["node", "--experimental-strip-types", str(REPO / "dot_local/share/steward-checks/allowance-check.ts"), "--review", "rev-737"],
            env=env, text=True, capture_output=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        picked = json.loads(r.stdout)
        self.assertEqual(picked["accounts"], ["antigravity", "claudeAgent"])

    def test_end_to_end_ranking_owner_waits_tail_read_and_action_log_privacy(self) -> None:
        self.plane_file.write_text(json.dumps([
            {"key": "AGENT-650", "title": "Secret owner-wait title", "priority": "urgent", "target_date": "2026-12-25", "start_date": None, "labels": [], "waits_for_owner": False, "created_at": "2026-12-23T01:00:00Z"},
            {"key": "AGENT-652", "title": "Secret folded-card title", "priority": "urgent", "target_date": "2026-12-25", "start_date": None, "labels": [], "waits_for_owner": False, "created_at": "2026-12-23T01:30:00Z"},
            {"key": "AGENT-478", "title": "Secret waits-for-michael title", "priority": "urgent", "target_date": "2026-12-26", "start_date": None, "labels": [], "waits_for_owner": True, "created_at": "2026-12-23T02:00:00Z"},
            {"key": "AGENT-623", "title": "Secret deadline title", "priority": "medium", "target_date": "2026-12-28", "start_date": None, "labels": [], "waits_for_owner": False, "created_at": "2026-12-24T23:50:00Z"},
            {"key": "AGENT-699", "title": "Future item", "priority": "urgent", "target_date": "2026-12-26", "start_date": "2026-12-30", "labels": [], "waits_for_owner": False, "created_at": "2026-12-20T01:00:00Z"},
        ]), encoding="utf-8")
        self.open_items_file.write_text(json.dumps([
            {"kind": "card", "item": "Plane: agent-650-alerts", "mover": "card"},
            {"kind": "gate", "item": "run-g:approve-plan", "mover": "gate", "folded_cards": [{"runId": "run-c", "rule": "link", "question": "Ship?", "item": "https://plane.example/browse/AGENT-652"}]},
        ]), encoding="utf-8")
        self._write_allowances("2026-12-25T06:58:00Z", [
            {"driver": "claudeAgent", "key": "kc", "kind": "weekly", "scope": "", "state": "ok", "left": 16.0, "headroomPerHour": 0.23, "mayUsePerHour": 0.84, "sessionLeft": 80.0, "resetsAt": "2026-12-26T02:00:00Z", "ageMinutes": 2},
            {"driver": "antigravity", "key": "kg", "kind": "weekly", "scope": "", "state": "ok", "left": 54.4, "headroomPerHour": 0.74, "mayUsePerHour": 1.39, "sessionLeft": 50.0, "resetsAt": "2026-12-26T22:04:19Z", "ageMinutes": 2},
            {"driver": "codex", "key": "kx", "kind": "weekly", "scope": "", "state": "low", "left": 13.0, "headroomPerHour": -3.94, "mayUsePerHour": 0.33, "sessionLeft": 90.0, "resetsAt": "2026-12-26T22:21:07Z", "ageMinutes": 2},
        ], pad_bytes=2_300_000)

        r_json = self.run_cli("--json")
        self.assertEqual(r_json.returncode, 0, r_json.stderr)
        data = json.loads(r_json.stdout)
        self.assertTrue(data["actionId"])
        self.assertEqual(data["pick"]["item"]["key"], "AGENT-623")
        self.assertEqual(data["pick"]["model"]["name"], "neon")
        self.assertEqual(data["ownerWaitCount"], 3)
        self.assertEqual(data["ownerWaits"], ["AGENT-478 (description)", "AGENT-650 (card)", "AGENT-652 (card)"])
        self.assertEqual([w["key"] for w in data["waiting"]], ["AGENT-623"])

        r_text = self.run_cli()
        self.assertEqual(r_text.returncode, 0, r_text.stderr)
        self.assertIn("Pick AGENT-623 on neon (+0.74 pts/h)", r_text.stdout)
        self.assertIn("AGENT-478 (description)", r_text.stdout)

        rows = self._log_rows()
        self.assertEqual([r["format"] for r in rows], ["json", "text"])
        self.assertEqual(len({r["action_id"] for r in rows}), 2)
        self.assertNotIn("Secret", self.log_path.read_text(encoding="utf-8"))

    def test_usage_error_and_stale_scan(self) -> None:
        self.plane_file.write_text(json.dumps([
            {"key": "AGENT-900", "title": "Waiting", "priority": "medium", "target_date": None, "start_date": None, "labels": [], "created_at": "2026-12-24T01:00:00Z"},
        ]), encoding="utf-8")
        self._write_allowances("2026-12-25T06:58:00Z", [
            {"driver": "antigravity", "key": "kg", "kind": "weekly", "scope": "", "state": "ok", "left": 54.4, "headroomPerHour": 0.74, "mayUsePerHour": 1.39, "sessionLeft": 50.0, "resetsAt": "2026-12-26T22:04:19Z", "ageMinutes": 2},
        ])
        r_exp = self.run_cli("--json", now="2026-12-25T09:30:00Z")
        self.assertEqual(r_exp.returncode, 0, r_exp.stderr)
        self.assertIsNone(json.loads(r_exp.stdout)["pick"])

        r_usage = self.run_cli("--json", "--unknown-flag")
        self.assertEqual(r_usage.returncode, 2)


if __name__ == "__main__":
    unittest.main()
