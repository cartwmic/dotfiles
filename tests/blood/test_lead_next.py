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

        # Real seat-models.json shape: `lead` has no `name` field.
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

    def _add_thread(self, tid: str, driver: str, created_at: str, settled_at: str | None = None, seat: str = "Lead") -> None:
        payload = {
            "createdBy": "agent",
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
            "LEAD_NEXT_T3_DB": str(self.t3_db),
            "SEAT_MODELS_PATH": str(self.seat_models),
        })
        if extra_env:
            env.update(extra_env)
        return subprocess.run([str(self._binary), *args], capture_output=True, text=True, timeout=30, env=env)

    def _log_rows(self) -> list[dict]:
        return [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_fresh_install_after_report_edit_without_compiler(self):
        plat = BLOOD_CLI.host_platform()
        if not plat:
            self.skipTest("unsupported download platform")
        fresh = self.dir / "fresh"
        for name in ("repo-facts", "components", "common", "lead-next"):
            shutil.copytree(REPO / "blood" / name, fresh / "blood" / name, ignore=shutil.ignore_patterns(".blood"))
        for name in ("workspace.blood", "package.lock"):
            shutil.copyfile(REPO / "blood" / name, fresh / "blood" / name)
        (fresh / "scripts").mkdir()
        shutil.copy2(REPO / "scripts/ci-install-tool.sh", fresh / "scripts/ci-install-tool.sh")
        pins = REPO / "scripts/ci-tool-pins.txt"
        version, repo, filename, digest, _ = BLOOD_CLI.read_pin(pins, "lead-next", plat)
        # The reviewed source precedes publication. Use its pre-edit filename until the
        # release pins arrive, then exercise the shipping filename unmodified.
        data = pins.read_text()
        if not BLOOD_CLI.read_pin(pins, "repo-facts", plat):
            stamp = BLOOD_CLI.expected_source_hashes(REPO)["lead-next"]
            candidate = f"lead-next-{stamp[:12]}-{plat}.tar.gz"
            data = data.replace(filename, candidate)
            filename = candidate
        archive = self.dir / repo / "releases/download" / version / filename
        archive.parent.mkdir(parents=True)
        BLOOD_CLI._write_deterministic_tar_gz(archive, "lead-next", self._binary)
        local = fresh / "scripts/ci-tool-pins.txt"
        local.write_text(data.replace(digest, BLOOD_CLI.sha256_file(archive)))
        with (fresh / "blood/repo-facts/main.blood").open("a") as report:
            report.write("\n// report-only edit\n")
        env = dict(HOME=str(fresh), PATH="/usr/bin:/bin", BLOOD_CC="/missing/clang",
                   CI_TOOL_BASE_URL=self.dir.as_uri(), CI_TOOL_RETRY_DELAY="0")
        self._binary = fresh / ".local/share/blood/bin/lead-next"
        self.assertFalse(self._binary.exists())
        subprocess.run([sys.executable, REPO / "scripts/blood.py", "apply", fresh], env=env, check=True, timeout=60)
        log = fresh / ".local/state/blood/install.jsonl"
        self.assertEqual(json.loads(log.read_text().splitlines()[-1])["packages"],
                         {"repo-facts": "prebuilt-stale", "lead-next": "prebuilt-ok"})
        self._add_thread("t", "antigravity", "2026-12-25T05:00:00Z")
        self._write_allowances("2026-12-25T06:58:00Z", [])
        result = self.run_cli("--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(json.loads(result.stdout)["actionId"])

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
        self.assertEqual(rows[0]["owner_waits"], ["AGENT-478 (description)", "AGENT-650 (card)", "AGENT-652 (card)"])
        self.assertEqual(len({r["action_id"] for r in rows}), 2)
        self.assertNotIn("Secret", self.log_path.read_text(encoding="utf-8"))

    def test_anti_stampede_ignores_builders_and_reviewers_and_tracks_cached_reading_age(self) -> None:
        self.plane_file.write_text(json.dumps([
            {"key": "AGENT-701", "title": "Work 1", "priority": "medium", "target_date": None, "start_date": None, "labels": [], "created_at": "2026-12-24T01:00:00Z"},
        ]), encoding="utf-8")
        # At 07:58Z Google still reports its 06:58Z cached reading (ageMinutes: 60).
        self._write_allowances("2026-12-25T07:58:00Z", [
            {"driver": "claudeAgent", "key": "kc", "kind": "weekly", "scope": "", "state": "ok", "left": 40.0, "headroomPerHour": 0.40, "mayUsePerHour": 0.90, "sessionLeft": 80.0, "resetsAt": "2026-12-26T02:00:00Z", "ageMinutes": 2},
            {"driver": "antigravity", "key": "kg", "kind": "weekly", "scope": "", "state": "ok", "left": 60.0, "headroomPerHour": 1.10, "mayUsePerHour": 1.50, "sessionLeft": 80.0, "resetsAt": "2026-12-26T22:04:19Z", "ageMinutes": 60},
        ])
        # A builder on claudeAgent must NOT block claudeAgent; a Lead on antigravity started at 07:01Z STILL blocks antigravity despite the 07:58Z scan timestamp.
        self._add_thread("mcp:launch:builder-claude", "claudeAgent", "2026-12-25T07:59:00Z", seat="Builder")
        self._add_thread("mcp:launch:lead-agy", "antigravity", "2026-12-25T07:01:00Z", seat="Lead")
        # A settled reviewer on antigravity must NOT cancel out the net-new Lead!
        self._add_thread("mcp:launch:rev-agy", "antigravity", "2026-12-25T05:00:00Z", settled_at="2026-12-25T07:10:00Z", seat="Reviewer")
        r1 = self.run_cli("--json", now="2026-12-25T08:00:00Z")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        d1 = json.loads(r1.stdout)
        self.assertEqual(d1["pick"]["model"]["name"], "opus")

        # Once a real older Lead on antigravity settles after 06:58Z, 1-for-1 replacement unlocks antigravity.
        self._add_thread("mcp:launch:old-lead-agy", "antigravity", "2026-12-25T05:00:00Z", settled_at="2026-12-25T07:15:00Z", seat="Lead")
        r2 = self.run_cli("--json", now="2026-12-25T08:00:00Z")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(json.loads(r2.stdout)["pick"]["model"]["name"], "neon")

    def test_hard_build_stale_reset_and_unnamed_sonnet_lead_fallback(self) -> None:
        # Remove lead_rotation so fallback runs: (1) Opus lead keeps its own 'Opus 5.6 low' label ahead of 'Opus 5.6 high' reviewer;
        # (2) Sonnet lead still covers normal jobs while Opus reviewer covers hard-build.
        raw = json.loads(self.seat_models.read_text(encoding="utf-8"))
        del raw["lead_rotation"]
        raw["reviewers"][0]["label"] = "Opus 5.6 high"
        raw["lead"] = {"label": "Opus 5.6 low", "instanceId": "claudeAgent", "model": "claude-opus-5-6", "options": []}
        self.seat_models.write_text(json.dumps(raw), encoding="utf-8")

        self.plane_file.write_text(json.dumps([
            {"key": "AGENT-800", "title": "Hard task", "priority": "urgent", "target_date": None, "start_date": None, "labels": ["hard-build"], "created_at": "2026-12-24T01:00:00Z"},
            {"key": "AGENT-801", "title": "Normal task", "priority": "medium", "target_date": None, "start_date": None, "labels": [], "created_at": "2026-12-24T02:00:00Z"},
        ]), encoding="utf-8")
        self._write_allowances("2026-12-25T06:58:00Z", [
            {"driver": "claudeAgent", "key": "kc", "kind": "weekly", "scope": "", "state": "ok", "left": 40.0, "headroomPerHour": 0.50, "mayUsePerHour": 1.00, "sessionLeft": 80.0, "resetsAt": "2026-12-26T02:00:00Z", "readingAt": "2026-12-25T06:56:00Z", "ageMinutes": 2},
            {"driver": "antigravity", "key": "kg", "kind": "weekly", "scope": "", "state": "ok", "left": 54.4, "headroomPerHour": 0.74, "mayUsePerHour": 1.39, "sessionLeft": 50.0, "resetsAt": "2026-12-26T22:04:19Z", "readingAt": "2026-12-25T06:56:00Z", "ageMinutes": 2},
        ])
        r_lead_opus = self.run_cli("--json", now="2026-12-25T07:05:00Z")
        self.assertEqual(r_lead_opus.returncode, 0, r_lead_opus.stderr)
        p_lo = json.loads(r_lead_opus.stdout)["pick"]
        self.assertEqual((p_lo["item"]["key"], p_lo["model"]["label"]), ("AGENT-800", "Opus 5.6 low"))

        # With Sonnet lead, hard-build still routes to Opus reviewer (never Sonnet).
        raw["lead"] = {"label": "Sonnet 5.5", "instanceId": "claudeAgent", "model": "claude-sonnet-5-5", "options": []}
        self.seat_models.write_text(json.dumps(raw), encoding="utf-8")
        r_opus = self.run_cli("--json", now="2026-12-25T07:05:00Z")
        self.assertEqual(r_opus.returncode, 0, r_opus.stderr)
        p_opus = json.loads(r_opus.stdout)["pick"]
        self.assertEqual((p_opus["item"]["key"], p_opus["model"]["model"]), ("AGENT-800", "claude-opus-5-6"))

        # Stale Claude (ageMinutes=110 at 06:58Z -> 127m old at 07:15Z) + reset Codex (07:00Z) -> AGENT-801 passes AGENT-800 onto Neon!
        self._write_allowances("2026-12-25T06:58:00Z", [
            {"driver": "claudeAgent", "key": "kc", "kind": "weekly", "scope": "", "state": "ok", "left": 40.0, "headroomPerHour": 0.90, "mayUsePerHour": 1.00, "sessionLeft": 80.0, "resetsAt": "2026-12-26T02:00:00Z", "ageMinutes": 110},
            {"driver": "antigravity", "key": "kg", "kind": "weekly", "scope": "", "state": "ok", "left": 54.4, "headroomPerHour": 0.74, "mayUsePerHour": 1.39, "sessionLeft": 50.0, "resetsAt": "2026-12-26T22:04:19Z", "ageMinutes": 5},
            {"driver": "codex", "key": "kx", "kind": "weekly", "scope": "", "state": "ok", "left": 50.0, "headroomPerHour": 1.50, "mayUsePerHour": 1.50, "sessionLeft": 90.0, "resetsAt": "2026-12-25T07:00:00Z", "ageMinutes": 0},
        ])
        r_stale = self.run_cli("--json", now="2026-12-25T07:15:00Z")
        self.assertEqual(r_stale.returncode, 0, r_stale.stderr)
        d_stale = json.loads(r_stale.stdout)
        self.assertEqual(d_stale["pick"]["item"]["key"], "AGENT-801")
        self.assertEqual(d_stale["pick"]["model"]["name"], "neon")
        self.assertEqual([s["key"] for s in d_stale["skipped"]], ["AGENT-800"])

        # Over-budget Claude skips hard-build and picks normal job on Google; verify JSON contract fields read by watchdog even when 5h-blocked.
        self._write_allowances("2026-12-25T07:00:00Z", [
            {"driver": "claudeAgent", "key": "kc", "kind": "weekly", "scope": "", "state": "low", "left": 10.0, "headroomPerHour": -0.50, "mayUsePerHour": 0.84, "sessionLeft": 80.0, "resetsAt": "2026-12-26T02:00:00Z", "ageMinutes": 2},
            {"driver": "antigravity", "key": "kg", "kind": "weekly", "scope": "", "state": "ok", "left": 54.4, "headroomPerHour": 0.74, "mayUsePerHour": 1.39, "sessionLeft": 8.0, "sessionResetsAt": "2026-12-25T07:20:00Z", "resetsAt": "2026-12-26T22:04:19Z", "ageMinutes": 2},
        ])
        r_5h = self.run_cli("--json", now="2026-12-25T07:15:00Z")
        self.assertEqual(r_5h.returncode, 0, r_5h.stderr)
        d_5h = json.loads(r_5h.stdout)
        self.assertIsNone(d_5h["pick"])
        by_inst = {m["instanceId"]: m for m in d_5h["models"]}
        self.assertFalse(by_inst["antigravity"]["eligible"])
        self.assertAlmostEqual(by_inst["antigravity"]["headroomPerHour"], 0.74)
        self.assertAlmostEqual(by_inst["claudeAgent"]["headroomPerHour"], -0.50)

        # After 5h reset at 07:20Z, Google becomes eligible and picks normal job while skipping hard-build.
        r = self.run_cli("--json", now="2026-12-25T07:25:00Z")
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertEqual(data["pick"]["item"]["key"], "AGENT-801")
        self.assertEqual(data["pick"]["model"]["name"], "neon")
        self.assertEqual([s["key"] for s in data["skipped"]], ["AGENT-800"])

        # Expired full scan (>2h elapsed) holds every model.
        r_exp = self.run_cli("--json", now="2026-12-25T09:30:00Z")
        self.assertEqual(r_exp.returncode, 0, r_exp.stderr)
        self.assertIsNone(json.loads(r_exp.stdout)["pick"])

    def test_fails_closed_when_sqlite_or_args_fail_and_logs_wait_reasons(self) -> None:
        self._add_thread("mcp:launch:existing", "antigravity", "2026-12-25T05:00:00Z")
        self.plane_file.write_text(json.dumps([
            {"key": "AGENT-900", "title": "Waiting", "priority": "medium", "target_date": None, "start_date": None, "labels": [], "created_at": "2026-12-24T01:00:00Z"},
        ]), encoding="utf-8")
        self._write_allowances("2026-12-25T06:58:00Z", [
            {"driver": "antigravity", "key": "kg", "kind": "weekly", "scope": "", "state": "low", "left": 54.4, "headroomPerHour": -0.74, "mayUsePerHour": 1.39, "sessionLeft": 50.0, "resetsAt": "2026-12-26T22:04:19Z", "ageMinutes": 2},
        ])
        r_wait = self.run_cli("--json")
        self.assertEqual(r_wait.returncode, 0, r_wait.stderr)
        self.assertIsNone(json.loads(r_wait.stdout)["pick"])

        bad_sqlite = _write_fake_bin(self.dir / "bad-sqlite", "echo 'database locked' >&2; exit 5")
        r_err = self.run_cli("--json", extra_env={"LEAD_NEXT_SQLITE_BIN": str(bad_sqlite), "LEAD_NEXT_ACTION_ID": "caller-corr-123"})
        self.assertEqual(r_err.returncode, 1)
        self.assertIn("database locked", r_err.stderr)

        r_usage = self.run_cli("--json", "--unknown-flag")
        self.assertEqual(r_usage.returncode, 2)

        rows = self._log_rows()
        self.assertEqual([r["outcome"] for r in rows], ["wait", "error", "usage-error"])
        self.assertTrue(rows[0]["wait_reasons"])
        self.assertEqual(rows[1]["action_id"], "caller-corr-123")
        self.assertEqual(len({r["action_id"] for r in rows}), 3)


if __name__ == "__main__":
    unittest.main()
