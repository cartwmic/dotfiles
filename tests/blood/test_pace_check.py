#!/usr/bin/env python3
"""blood/pace-check: end-to-end tests against the compiled Blood `pace-check` binary.

Covers all three owner examples (hold lowest rank and auto-resume in rank order with
all messages kept, owner card answer bypasses hold immediately, off switch flushes
held chats and retries failed sends), real `t3 thread send <thread> -` stdin framing,
release nonce protection, Antigravity `lastUserInput` + `invocationNum` gating,
scheduled continuation bypass, Claude one-shot `claude -p` helper bypass, corrupt/
unwritable queue fail-open, refilled plan recovery, `ack-notices` retry, and Codex
`session_id` lookup under a live WAL writer.

    python3 tests/blood/test_pace_check.py -v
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
        self.fail_flag = self.dir / "t3-fail"
        # Validate exact real `t3 thread send <thread> -` CLI contract (reject unknown flags like --client-request-id, require stdin `-`).
        t3_script = self.dir / "fake_t3.py"
        t3_script.write_text(
            "import json, os, sys\n"
            f"fail_flag = {json.dumps(str(self.fail_flag))}\n"
            f"log_path = {json.dumps(str(self.sends_log))}\n"
            "args = sys.argv[1:]\n"
            "if len(args) != 4 or args[0] != 'thread' or args[1] != 'send' or args[3] != '-':\n"
            "    sys.stderr.write('Unrecognized flag or bad args: ' + repr(args) + '\\n')\n"
            "    sys.exit(2)\n"
            "body = sys.stdin.read()\n"
            "if os.path.exists(fail_flag):\n"
            "    sys.stderr.write('simulated t3 delivery outage\\n')\n"
            "    sys.exit(1)\n"
            "open(log_path, 'a').write(json.dumps({'thread': args[2], 'body': body}) + '\\n')\n",
            encoding="utf-8",
        )
        self.fake_t3 = _write_fake_bin(self.dir / "fake-t3", f'exec "{sys.executable}" "{t3_script}" "$@"')
        # Production account->plan map comes solely from workflows.jsonl allowance rows.
        self.workflows_log.write_text(
            json.dumps({
                "action": "allowances",
                "allowances": [
                    {"key": "acc-codex", "driver": "codex", "kind": "weekly", "scope": ""},
                    {"key": "acc-agy", "driver": "antigravity", "kind": "weekly", "scope": ""},
                    {"key": "acc-claude", "driver": "claudeAgent", "kind": "weekly", "scope": ""},
                ],
            }) + "\n",
            encoding="utf-8",
        )

    def _add_thread(self, tid: str, driver: str, model: str, title: str, *, seat: str = "Lead", created_at: str = "2026-12-28T01:00:00Z", settled_at: str | None = None) -> None:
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
                "settledAt": settled_at,
            }),
        )
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_messages",
            message_id=f"m-{tid}-0",
            thread_id=tid,
            role="user",
            created_at=created_at,
            payload_json=json.dumps({"text": f"Seat: {seat} — {title}", "createdBy": "agent"}),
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

    def test_over_pace_holds_in_rank_order_protects_release_nonce_and_acks_notices(self) -> None:
        self._add_thread("t-top", "codex", "gpt-6.3-astra", "Top request")
        self._add_thread("t-mid", "codex", "gpt-6.3-astra", "Mid priority job")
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
        self._add_run("r2", "t-mid", "codex", "gpt-6.3-astra", "2026-12-28T04:00:00Z", "2026-12-28T06:00:00Z")
        self._add_run("r3", "t-low", "codex", "gpt-6.3-astra", "2026-12-28T04:00:00Z", "2026-12-28T06:00:00Z")
        self._add_run("r4", "t-agy", "antigravity", "gemini-4-neon", "2026-12-28T02:00:00Z", "2026-12-28T03:00:00Z")

        self.assertEqual(self.run_cli("mark", "t-top", "--rank", "1", "--top").returncode, 0)
        self.assertEqual(self.run_cli("mark", "t-mid", "--rank", "3").returncode, 0)
        self.assertEqual(self.run_cli("mark", "t-low", "--rank", "5").returncode, 0)
        self.assertEqual(self.run_cli("mark", "t-agy", "--rank", "6").returncode, 0)

        # Lowest-ranked chat holds first; mid passes while low is unheld, then holds once low is held.
        h1 = self.run_cli("hook", "codex", stdin=json.dumps({"prompt": "step A"}), extra_env={"T3CODE_THREAD_ID": "t-low"})
        self.assertEqual(json.loads(h1.stdout)["decision"], "block")
        h2 = self.run_cli("hook", "codex", now="2026-12-28T06:05:00Z", stdin=json.dumps({"prompt": "step B"}), extra_env={"T3CODE_THREAD_ID": "t-low"})
        self.assertEqual(json.loads(h2.stdout)["decision"], "block")

        hm = self.run_cli("hook", "codex", now="2026-12-28T06:10:00Z", stdin=json.dumps({"prompt": "mid step"}), extra_env={"T3CODE_THREAD_ID": "t-mid"})
        self.assertEqual(json.loads(hm.stdout)["decision"], "block")

        # Example 2: owner card answer passes immediately even while held.
        h_card = self.run_cli("hook", "codex", now="2026-12-28T06:11:00Z", stdin=json.dumps({"prompt": "Decision answered: go\n(answered by Main)"}), extra_env={"T3CODE_THREAD_ID": "t-low"})
        self.assertEqual(h_card.stdout, "")

        # Now only top-ranked work remains active -> passes and records top-only alert.
        h_top = self.run_cli("hook", "codex", now="2026-12-28T06:12:00Z", stdin=json.dumps({"prompt": "Work on top item"}), extra_env={"T3CODE_THREAD_ID": "t-top"})
        self.assertEqual(h_top.stdout, "")

        # Tick without ack-notices: notices stay pending and repeat until acked.
        t1 = self.run_cli("tick", "--json", now="2026-12-28T06:15:00Z")
        rep1 = json.loads(t1.stdout)
        self.assertEqual(rep1["released"], [])
        self.assertEqual(len(rep1["top_only_alerts"]), 1)
        self.assertEqual(len(rep1["room_offers"]), 1)
        self.assertEqual([u["thread"] for u in rep1["unranked"]], ["t-unranked"])

        t1_retry = self.run_cli("tick", "--json", now="2026-12-28T06:20:00Z")
        self.assertEqual([u["thread"] for u in json.loads(t1_retry.stdout)["unranked"]], ["t-unranked"])

        ack = self.run_cli(
            "ack-notices",
            now="2026-12-28T06:20:01Z",
            stdin=json.dumps({
                "unranked": ["t-unranked"],
                "top_only_plans": rep1["top_only_plans"],
                "room_offer_plans": rep1["room_offer_plans"],
            }),
        )
        self.assertEqual(ack.returncode, 0, ack.stderr)

        # After room opens, highest-ranked held chat (t-mid, rank 3) resumes FIRST, then t-low (rank 5) on next tick.
        t2 = self.run_cli("tick", "--json", now="2026-12-28T08:30:00Z")
        rep2 = json.loads(t2.stdout)
        self.assertEqual(rep2["released"], ["t-mid"])
        self.assertEqual(rep2["unranked"], [])
        sends = [json.loads(line) for line in self.sends_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(sends[0]["thread"], "t-mid")
        body_mid = sends[0]["body"]
        self.assertIn("[pace-check-release:", body_mid)

        # While t-mid's release run is queued in T3, t-low MUST NOT release yet.
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_messages",
            message_id="m-mid-rel",
            thread_id="t-mid",
            role="user",
            created_at="2026-12-28T08:30:05Z",
            payload_json=json.dumps({"text": body_mid}),
        )
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_runs",
            run_id="r-mid-queued",
            thread_id="t-mid",
            provider_instance_id="codex",
            requested_at="2026-12-28T08:30:06Z",
            completed_at=None,
            status="queued",
            payload_json=json.dumps({"userMessageId": "m-mid-rel"}),
        )
        t3_wait = self.run_cli("tick", "--json", now="2026-12-28T08:35:00Z")
        self.assertEqual(json.loads(t3_wait.stdout)["released"], [])
        # If the queued run is cancelled before starting (no startedAt), tick retries t-mid first in rank order.
        t3_store.update(
            self.t3_home,
            "orchestration_v2_projection_runs",
            "run_id",
            "r-mid-queued",
            completed_at="2026-12-28T08:35:35Z",
            status="cancelled",
        )
        t3_retry_mid = self.run_cli("tick", "--json", now="2026-12-28T08:35:40Z")
        self.assertEqual(json.loads(t3_retry_mid.stdout)["released"], ["t-mid"])
        sends_mid3 = [json.loads(line) for line in self.sends_log.read_text(encoding="utf-8").splitlines() if json.loads(line)["thread"] == "t-mid"]
        self.assertIn("[pace-check-release:", sends_mid3[-1]["body"])
        # Once T3 actually started the retried release run (startedAt present), tick reconciles and releases t-low.
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_messages",
            message_id="m-mid3-rel",
            thread_id="t-mid",
            role="user",
            created_at="2026-12-28T08:35:42Z",
            payload_json=json.dumps({"text": sends_mid3[-1]["body"]}),
        )
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_runs",
            run_id="r-mid3-rel",
            thread_id="t-mid",
            provider_instance_id="codex",
            requested_at="2026-12-28T08:35:45Z",
            completed_at="2026-12-28T08:36:00Z",
            status="completed",
            payload_json=json.dumps({"startedAt": "2026-12-28T08:35:46Z", "userMessageId": "m-mid3-rel"}),
        )
        # Once t-mid's resumed turn started in T3, t-low (rank 5) releases on the next tick.
        t4 = self.run_cli("tick", "--json", now="2026-12-28T08:40:00Z")
        rep4 = json.loads(t4.stdout)
        self.assertEqual(rep4["released"], ["t-low"])
        sends = [json.loads(line) for line in self.sends_log.read_text(encoding="utf-8").splitlines()]
        low_send = [s for s in sends if s["thread"] == "t-low"][0]
        body_low = low_send["body"]
        self.assertIn("held since 2026-12-28T06:00:00Z", body_low)
        self.assertLess(body_low.index("step A"), body_low.index("step B"))

        # Exact released message passes and consumes its nonce token.
        h_rel = self.run_cli("hook", "codex", now="2026-12-28T08:40:05Z", stdin=json.dumps({"prompt": body_low}), extra_env={"T3CODE_THREAD_ID": "t-low"})
        self.assertEqual(h_rel.stdout, "")

    def test_claude_oneshot_helper_antigravity_last_user_input_and_scheduled_continuation(self) -> None:
        self._add_thread("t-claude", "claudeAgent", "claude-opus-5-6", "Claude lead")
        self._add_thread("t-agy", "antigravity", "gemini-4-neon", "Agy lead")
        self._write_history([
            {"at": "2026-12-28T02:00:00Z", "account": "acc-claude", "usedPercent": 40, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T06:00:00Z", "account": "acc-claude", "usedPercent": 55, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T02:00:00Z", "account": "acc-agy", "usedPercent": 40, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T06:00:00Z", "account": "acc-agy", "usedPercent": 55, "resetsAt": "2026-12-30T06:00:00Z"},
        ])
        self._add_run("r1", "t-claude", "claudeAgent", "claude-opus-5-6", "2026-12-28T04:00:00Z", "2026-12-28T06:00:00Z")
        self._add_run("r2", "t-agy", "antigravity", "gemini-4-neon", "2026-12-28T04:00:00Z", "2026-12-28T06:00:00Z")
        self.assertEqual(self.run_cli("mark", "t-claude", "--rank", "4").returncode, 0)
        self.assertEqual(self.run_cli("mark", "t-agy", "--rank", "4").returncode, 0)

        # Normal Claude turn on over-pace plan is blocked; one-shot `claude -p` helper passes immediately.
        fake_ps = _write_fake_bin(self.dir / "fake-ps", 'echo "1 /usr/local/bin/claude -p --model claude-haiku"')
        oneshot = self.run_cli(
            "hook", "claude",
            stdin=json.dumps({"prompt": "judge this diff"}),
            extra_env={"T3CODE_THREAD_ID": "t-claude", "PACE_CHECK_PS": str(fake_ps)},
        )
        self.assertEqual(oneshot.stdout, "")

        real_claude_ps = _write_fake_bin(self.dir / "fake-ps-stream", 'echo "1 /usr/local/bin/claude --input-format stream-json"')
        held_claude = self.run_cli(
            "hook", "claude",
            stdin=json.dumps({"prompt": "continue lead work"}),
            extra_env={"T3CODE_THREAD_ID": "t-claude", "PACE_CHECK_PS": str(real_claude_ps)},
        )
        self.assertEqual(json.loads(held_claude.stdout)["decision"], "block")

        # One-shot `codex exec` helper inheriting parent Claude thread ID passes immediately without queueing on the parent.
        codex_exec_ps = _write_fake_bin(self.dir / "fake-ps-codex-exec", 'echo "1 /usr/local/bin/codex exec --ephemeral"')
        codex_helper = self.run_cli(
            "hook", "codex",
            stdin=json.dumps({"session_id": "ephemeral-1", "prompt": "judge this diff"}),
            extra_env={"T3CODE_THREAD_ID": "t-claude", "PACE_CHECK_PS": str(codex_exec_ps)},
        )
        self.assertEqual(codex_helper.stdout, "")

        # Scheduled continuation into an existing ranked lead thread passes even when a newer ordinary follow-up row exists,
        # because the active run's userMessageId identifies the scheduled alarm.
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_messages",
            message_id="scheduled-task-message:scheduled-task:abc:1:scheduled",
            thread_id="t-claude",
            role="user",
            created_at="2026-12-28T06:01:00Z",
            payload_json=json.dumps({"text": "Scheduled check", "scheduledTaskId": "scheduled-task:abc", "createdBy": "agent"}),
        )
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_messages",
            message_id="m-ordinary-followup",
            thread_id="t-claude",
            role="user",
            created_at="2026-12-28T06:01:02Z",
            payload_json=json.dumps({"text": "Ordinary follow-up", "createdBy": "agent"}),
        )
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_runs",
            run_id="r-sched-active",
            thread_id="t-claude",
            provider_instance_id="claudeAgent",
            requested_at="2026-12-28T06:01:03Z",
            completed_at=None,
            status="running",
            payload_json=json.dumps({"startedAt": "2026-12-28T06:01:03Z", "userMessageId": "scheduled-task-message:scheduled-task:abc:1:scheduled"}),
        )
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_runs",
            run_id="r-ordinary-queued",
            thread_id="t-claude",
            provider_instance_id="claudeAgent",
            requested_at="2026-12-28T06:01:04Z",
            completed_at=None,
            status="queued",
            payload_json=json.dumps({"userMessageId": "m-ordinary-followup"}),
        )
        sched = self.run_cli(
            "hook", "claude",
            now="2026-12-28T06:01:05Z",
            stdin=json.dumps({"prompt": "Scheduled check"}),
            extra_env={"T3CODE_THREAD_ID": "t-claude", "PACE_CHECK_PS": str(real_claude_ps)},
        )
        self.assertEqual(sched.stdout, "")

        # Antigravity invocationNum == 1 passes; lastUserInput owner card answer passes even when SQLite lags;
        # held Antigravity output strictly uses {"errorMessage": {"userMessage": "..."}}.
        mid = self.run_cli("hook", "antigravity", stdin=json.dumps({"invocationNum": 1}), extra_env={"T3CODE_THREAD_ID": "t-agy"})
        self.assertEqual(mid.stdout, "{}")
        card_agy = self.run_cli(
            "hook", "antigravity",
            stdin=json.dumps({"invocationNum": 0, "lastUserInput": "Decision: yes\n(answered by Main)"}),
            extra_env={"T3CODE_THREAD_ID": "t-agy"},
        )
        self.assertEqual(card_agy.stdout, "{}")
        # Antigravity reactive wakeup (background task / server restart) has last transcript step != USER_INPUT,
        # even when that trailing line exceeds 512 KB (e.g. a screenshot or huge tool output): must pass cleanly.
        transcript = self.dir / "agy-transcript.jsonl"
        transcript.write_text(
            json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "Earlier prompt"}) + "\n"
            + json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "content": "x" * 600_000}) + "\n",
            encoding="utf-8",
        )
        reactive = self.run_cli(
            "hook", "antigravity",
            stdin=json.dumps({"invocationNum": 0, "lastUserInput": "Earlier prompt", "transcriptPath": str(transcript)}),
            extra_env={"T3CODE_THREAD_ID": "t-agy"},
        )
        self.assertEqual(reactive.stdout, "{}")
        # Unreadable / missing transcriptPath fails open on Antigravity (never risks a loop).
        missing_tr = self.run_cli(
            "hook", "antigravity",
            stdin=json.dumps({"invocationNum": 0, "lastUserInput": "Earlier prompt", "transcriptPath": str(self.dir / "missing.jsonl")}),
            extra_env={"T3CODE_THREAD_ID": "t-agy"},
        )
        self.assertEqual(missing_tr.stdout, "{}")
        # Fresh user turn appends USER_INPUT before PreInvocation: held once; retrying the same step_index is deduplicated,
        # while consecutive distinct steps with identical text ("continue", "continue") and ("stop", "continue") are all preserved.
        with transcript.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 2, "type": "USER_INPUT", "content": "continue"}) + "\n")
        held_agy = self.run_cli(
            "hook", "antigravity",
            stdin=json.dumps({"invocationNum": 0, "lastUserInput": "continue", "transcriptPath": str(transcript)}),
            extra_env={"T3CODE_THREAD_ID": "t-agy"},
        )
        held_agy_json = json.loads(held_agy.stdout)
        self.assertEqual(held_agy_json["terminationBehavior"], "terminate")
        self.assertIsInstance(held_agy_json["injectSteps"][0]["systemMessage"], dict)
        self.assertIn("user_markdown", held_agy_json["injectSteps"][0]["systemMessage"]["metadata"])
        self.assertNotIn("errorMessage", held_agy_json["injectSteps"][0])
        self.assertTrue(held_agy_json["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"])
        held_dup = self.run_cli(
            "hook", "antigravity",
            stdin=json.dumps({"invocationNum": 0, "lastUserInput": "continue", "transcriptPath": str(transcript)}),
            extra_env={"T3CODE_THREAD_ID": "t-agy"},
        )
        self.assertEqual(json.loads(held_dup.stdout)["terminationBehavior"], "terminate")
        with transcript.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 3, "type": "USER_INPUT", "content": "continue"}) + "\n")
        self.run_cli(
            "hook", "antigravity",
            stdin=json.dumps({"invocationNum": 0, "lastUserInput": "continue", "transcriptPath": str(transcript)}),
            extra_env={"T3CODE_THREAD_ID": "t-agy"},
        )
        with transcript.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 4, "type": "USER_INPUT", "content": "next step"}) + "\n")
        self.run_cli(
            "hook", "antigravity",
            stdin=json.dumps({"invocationNum": 0, "lastUserInput": "next step", "transcriptPath": str(transcript)}),
            extra_env={"T3CODE_THREAD_ID": "t-agy"},
        )
        q_after = json.loads((self.state_dir / "queue.json").read_text(encoding="utf-8"))
        agy_held = [h for h in q_after["held"] if h["thread"] == "t-agy"]
        self.assertEqual(len(agy_held), 1)
        self.assertEqual([m["prompt"] for m in agy_held[0]["messages"]], ["continue", "continue", "next step"])

        # Held message with attachments preserves attachment name and disk path in queue.json.
        self._add_thread("t-claude-att", "claudeAgent", "claude-opus-5-6", "Claude att lead")
        self.run_cli("mark", "t-claude-att", "--rank", "30")
        att_dir = self.t3_home / "userdata" / "attachments"
        att_dir.mkdir(parents=True, exist_ok=True)
        att_file = att_dir / "att-img-1.png"
        att_file.write_bytes(b"PNG")
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_messages",
            message_id="m-att-1",
            thread_id="t-claude-att",
            role="user",
            created_at="2026-12-28T06:02:00Z",
            payload_json=json.dumps({
                "text": "See screenshot",
                "attachments": [{"type": "image", "id": "att-img-1", "name": "shot.png", "mimeType": "image/png"}],
            }),
        )
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_runs",
            run_id="r-att-1",
            thread_id="t-claude-att",
            provider_instance_id="claudeAgent",
            requested_at="2026-12-28T06:02:00Z",
            completed_at=None,
            status="running",
            payload_json=json.dumps({"userMessageId": "m-att-1"}),
        )
        self.run_cli(
            "hook", "claude",
            now="2026-12-28T06:02:01Z",
            stdin=json.dumps({"prompt": "See screenshot"}),
            extra_env={"T3CODE_THREAD_ID": "t-claude-att", "PACE_CHECK_PS": str(real_claude_ps)},
        )
        q_att = json.loads((self.state_dir / "queue.json").read_text(encoding="utf-8"))
        claude_held = [h for h in q_att["held"] if h["thread"] == "t-claude-att"]
        self.assertEqual(len(claude_held), 1)
        self.assertIn("shot.png", claude_held[0]["messages"][-1]["prompt"])
        self.assertIn(str(att_file), claude_held[0]["messages"][-1]["prompt"])

        # Moving a held chat to a plan that has room (codex is under pace here) lets the follow-up pass
        # immediately and carries the earlier waiting message in additionalContext even if t3 send is down.
        self._write_history([
            {"at": "2026-12-28T02:00:00Z", "account": "acc-agy", "usedPercent": 40, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T06:00:00Z", "account": "acc-agy", "usedPercent": 55, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T02:00:00Z", "account": "acc-codex", "usedPercent": 10, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T06:00:00Z", "account": "acc-codex", "usedPercent": 11, "resetsAt": "2026-12-30T06:00:00Z"},
        ])
        self._add_thread("t-moved", "codex", "gpt-6.3-astra", "Moved lead")
        self.run_cli("mark", "t-moved", "--rank", "25")
        q_cur = json.loads((self.state_dir / "queue.json").read_text(encoding="utf-8"))
        q_cur["held"].append({
            "thread": "t-moved",
            "plan": "antigravity",
            "harness": "antigravity",
            "held_since": "2026-12-28T05:50:00Z",
            "held_since_ms": 1798437000000,
            "pending_nonce": "",
            "pending_max_seq": 0,
            "pending_sent_ms": 0,
            "messages": [
                {"seq": 100, "ts": "2026-12-28T05:50:00Z", "sender": "agent", "prompt": "earlier stop", "source_id": "ag-step:1"}
            ],
        })
        q_cur["next_seq"] = max(q_cur.get("next_seq", 1), 101)
        (self.state_dir / "queue.json").write_text(json.dumps(q_cur), encoding="utf-8")
        self.fail_flag.write_text("1", encoding="utf-8")
        moved_res = self.run_cli(
            "hook", "codex",
            now="2026-12-28T06:03:00Z",
            stdin=json.dumps({"prompt": "Start on Codex"}),
            extra_env={"T3CODE_THREAD_ID": "t-moved"},
        )
        self.fail_flag.unlink()
        moved_out = json.loads(moved_res.stdout)
        self.assertNotIn("decision", moved_out)
        self.assertIn("earlier stop", moved_out["hookSpecificOutput"]["additionalContext"])
        q_moved = json.loads((self.state_dir / "queue.json").read_text(encoding="utf-8"))
        self.assertEqual([h for h in q_moved["held"] if h["thread"] == "t-moved"], [])

    def test_off_reports_flush_failure_retries_on_tick_and_leaves_no_stale_tokens_on_reenable(self) -> None:
        self._add_thread("t-agy", "antigravity", "gemini-4-neon", "Agy lead")
        self._write_history([
            {"at": "2026-12-28T02:00:00Z", "account": "acc-agy", "usedPercent": 40, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T06:00:00Z", "account": "acc-agy", "usedPercent": 55, "resetsAt": "2026-12-30T06:00:00Z"},
        ])
        self._add_run("r1", "t-agy", "antigravity", "gemini-4-neon", "2026-12-28T04:00:00Z", "2026-12-28T06:00:00Z")
        self.assertEqual(self.run_cli("mark", "t-agy", "--rank", "4").returncode, 0)
        h = self.run_cli("hook", "antigravity", stdin=json.dumps({"invocationNum": 0, "lastUserInput": "work"}), extra_env={"T3CODE_THREAD_ID": "t-agy"})
        self.assertEqual(json.loads(h.stdout)["terminationBehavior"], "terminate")

        # Simulate t3 delivery outage during `pace-check off`: must exit 1 and keep chat queued.
        self.fail_flag.write_text("1", encoding="utf-8")
        off_fail = self.run_cli("off", now="2026-12-28T06:05:00Z")
        self.assertEqual(off_fail.returncode, 1)
        self.assertTrue(self.off_file.is_file())
        q_after_fail = json.loads((self.state_dir / "queue.json").read_text(encoding="utf-8"))
        self.assertEqual([c["thread"] for c in q_after_fail["held"]], ["t-agy"])

        # Once t3 recovers, watchdog `tick` retries via the same release path while off.
        # Messages remain in queue.held until the run carrying them starts.
        self.fail_flag.unlink()
        tick_retry = self.run_cli("tick", "--json", now="2026-12-28T06:10:00Z")
        rep = json.loads(tick_retry.stdout)
        self.assertTrue(rep["off"])
        self.assertEqual(rep["released"], ["t-agy"])
        sends_off = [json.loads(line) for line in self.sends_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(sends_off), 1)
        self.assertIn("work", sends_off[0]["body"])
        # Once the resumed run starts in T3, the next tick prunes the held entry.
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_messages",
            message_id="m-off-rel",
            thread_id="t-agy",
            role="user",
            created_at="2026-12-28T06:10:05Z",
            payload_json=json.dumps({"text": sends_off[0]["body"]}),
        )
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_runs",
            run_id="r-off-rel",
            thread_id="t-agy",
            provider_instance_id="antigravity",
            requested_at="2026-12-28T06:10:05Z",
            completed_at="2026-12-28T06:10:20Z",
            status="completed",
            payload_json=json.dumps({"startedAt": "2026-12-28T06:10:06Z", "userMessageId": "m-off-rel"}),
        )
        tick_pruned = self.run_cli("tick", "--json", now="2026-12-28T06:10:30Z")
        self.assertEqual(json.loads(tick_pruned.stdout)["held"], [])

        # Re-enable with `pace-check on`: removes off switch and holds the next over-pace turn.
        self.assertEqual(self.run_cli("on", now="2026-12-28T06:11:00Z").returncode, 0)
        h_again = self.run_cli("hook", "antigravity", now="2026-12-28T06:12:00Z", stdin=json.dumps({"invocationNum": 0, "lastUserInput": "work again"}), extra_env={"T3CODE_THREAD_ID": "t-agy"})
        self.assertEqual(json.loads(h_again.stdout)["terminationBehavior"], "terminate")

        # Pre-launch pending item rank promotes on Turn 1 of a brand-new thread before spending allowance.
        self._add_thread("t-new-item", "antigravity", "gemini-4-neon", "New item lead")
        self.assertEqual(self.run_cli("mark", "item:JOB-99", "--rank", "7", now="2026-12-28T06:15:01Z").returncode, 0)
        h_turn1 = self.run_cli(
            "hook", "antigravity", now="2026-12-28T06:15:02Z",
            stdin=json.dumps({"invocationNum": 0, "lastUserInput": "Seat: Lead\nBoard item: JOB-99\nStart work"}),
            extra_env={"T3CODE_THREAD_ID": "t-new-item"},
        )
        self.assertEqual(json.loads(h_turn1.stdout)["terminationBehavior"], "terminate")
        ranks_after = json.loads((self.state_dir / "ranks.json").read_text(encoding="utf-8"))["entries"]
        self.assertTrue(any(e["thread"] == "t-new-item" and e["rank"] == 7 for e in ranks_after))
        self.assertFalse(any(e["thread"] == "item:JOB-99" for e in ranks_after))

    def test_corrupt_queue_fails_open_without_overwriting_and_wal_codex_lookup_works(self) -> None:
        self._add_thread("t-wal", "codex", "gpt-6.3-astra", "WAL lead")
        self._write_history([
            {"at": "2026-12-28T02:00:00Z", "account": "acc-codex", "usedPercent": 40, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T06:00:00Z", "account": "acc-codex", "usedPercent": 55, "resetsAt": "2026-12-30T06:00:00Z"},
        ])
        self._add_run("r1", "t-wal", "codex", "gpt-6.3-astra", "2026-12-28T04:00:00Z", "2026-12-28T06:00:00Z")
        self.assertEqual(self.run_cli("mark", "t-wal", "--rank", "3").returncode, 0)

        # Corrupt queue.json -> hook fails open and preserves the unreadable file intact.
        self.state_dir.mkdir(parents=True, exist_ok=True)
        (self.state_dir / "queue.json").write_text("{broken json", encoding="utf-8")
        corrupt = self.run_cli("hook", "codex", stdin=json.dumps({"prompt": "hi"}), extra_env={"T3CODE_THREAD_ID": "t-wal"})
        self.assertEqual(corrupt.returncode, 0)
        self.assertEqual(corrupt.stdout, "")
        self.assertEqual((self.state_dir / "queue.json").read_text(encoding="utf-8"), "{broken json")
        (self.state_dir / "queue.json").unlink()

        # Live WAL writer: Codex session_id resolves thread_id and holds over-pace turn.
        with t3_store.wal_writer(
            self.t3_home,
            "orchestration_v2_projection_provider_threads",
            thread_id="t-wal",
            driver="codex",
            provider_instance_id="codex",
            updated_at="2026-12-28T05:59:00Z",
            payload_json=json.dumps({"nativeThreadRef": {"nativeId": "sess-wal-42"}}),
        ):
            res = self.run_cli("hook", "codex", stdin=json.dumps({"session_id": "sess-wal-42", "prompt": "Start turn"}), extra_env={"T3CODE_THREAD_ID": ""})
            self.assertEqual(res.returncode, 0)
            self.assertEqual(json.loads(res.stdout)["decision"], "block")

    def test_manual_reset_overrides_beacon(self) -> None:
        self._write_history([
            {"at": "2026-12-28T06:00:00Z", "account": "acc-codex", "usedPercent": 30, "resetsAt": "2026-12-30T06:00:00Z"},
        ])

        def codex():
            result = self.run_cli("list", "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            return next(p for p in json.loads(result.stdout)["paces"] if p["plan"] == "codex")

        (self.allow_dir / "announced.json").write_text(json.dumps({
            "announcedAt": "2026-12-28T05:00:00.000Z", "resetsAt": "2026-12-28T10:00:00.000Z",
        }))
        self.assertAlmostEqual(codex()["hours_to_reset"], 4)
        (self.allow_dir / "expected.json").write_text(json.dumps({
            "codex": {"resetsAt": "2026-12-28T16:00:00Z", "keep": 15},
        }))
        self.assertAlmostEqual(codex()["hours_to_reset"], 10)
        # A stale manual entry from the previous week falls back to the active announced deadline.
        (self.allow_dir / "expected.json").write_text(json.dumps({
            "codex": {"resetsAt": "2026-12-20T16:00:00Z", "keep": 15},
        }))
        self.assertAlmostEqual(codex()["hours_to_reset"], 4)
        # A same-week manual entry that refilled 4 days ago (outside the 3-day pace window) falls back to announced.
        self._write_history([
            {"at": "2026-12-23T12:00:00Z", "account": "acc-codex", "usedPercent": 60, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-24T12:00:00Z", "account": "acc-codex", "usedPercent": 10, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T06:00:00Z", "account": "acc-codex", "usedPercent": 30, "resetsAt": "2026-12-30T06:00:00Z"},
        ])
        exp_file = self.allow_dir / "expected.json"
        exp_file.write_text(json.dumps({
            "codex": {"resetsAt": "2026-12-24T10:00:00Z", "keep": 15},
        }))
        os.utime(exp_file, (1798027200, 1798027200))  # 2026-12-23T12:00:00Z
        self.assertAlmostEqual(codex()["hours_to_reset"], 4)

    def test_top_mark_releases_immediately_and_queue_held_release_and_install_slot_work(self) -> None:
        # Replays the 2026-12-28 17:49-18:24 UTC faults:
        # 1) A held chat marked --top releases at once and never holds further messages on an old queue entry.
        self._add_thread("t-top337", "codex", "gpt-6.3-astra", "AGENT-337 lead")
        self._write_history([
            {"at": "2026-12-28T16:00:00Z", "account": "acc-codex", "usedPercent": 40, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T17:48:00Z", "account": "acc-codex", "usedPercent": 58, "resetsAt": "2026-12-30T06:00:00Z"},
        ])
        self._add_run("r-337", "t-top337", "codex", "gpt-6.3-astra", "2026-12-28T16:00:00Z", "2026-12-28T17:48:00Z")
        self.assertEqual(self.run_cli("mark", "t-top337", "--rank", "2", now="2026-12-28T17:48:00Z").returncode, 0)

        h1 = self.run_cli("hook", "codex", now="2026-12-28T17:49:00Z", stdin=json.dumps({"prompt": "queued msg 1"}), extra_env={"T3CODE_THREAD_ID": "t-top337"})
        self.assertEqual(json.loads(h1.stdout)["decision"], "block")

        # Mark --top: immediately sends release for queued msg 1.
        m_top = self.run_cli("mark", "t-top337", "--rank", "2", "--top", now="2026-12-28T17:49:17Z")
        self.assertEqual(m_top.returncode, 0)
        sends = [json.loads(line) for line in self.sends_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(sends), 1)
        self.assertIn("queued msg 1", sends[0]["body"])

        # A new message arrives while release is still queued: must PASS (not hold) and carry queued msg 1.
        h2 = self.run_cli("hook", "codex", now="2026-12-28T18:07:03Z", stdin=json.dumps({"prompt": "review arrived"}), extra_env={"T3CODE_THREAD_ID": "t-top337"})
        h2_out = json.loads(h2.stdout)
        self.assertNotIn("decision", h2_out)
        self.assertIn("queued msg 1", h2_out["hookSpecificOutput"]["additionalContext"])
        q_after_top = json.loads((self.state_dir / "queue.json").read_text(encoding="utf-8"))
        self.assertEqual(q_after_top["held"], [])

        # Subsequent messages pass straight through with empty output.
        h3 = self.run_cli("hook", "codex", now="2026-12-28T18:07:10Z", stdin=json.dumps({"prompt": "merge notice"}), extra_env={"T3CODE_THREAD_ID": "t-top337"})
        self.assertEqual(h3.stdout, "")

        # 2) Antigravity hold uses systemMessage (not errorMessage) and a queueHeld=true release in T3
        # is immediately cleared on pace-check release instead of returning "release already in flight".
        self._add_thread("t-agy608", "antigravity", "gemini-4-neon", "Agy lead 608")
        self._write_history([
            {"at": "2026-12-28T16:00:00Z", "account": "acc-agy", "usedPercent": 40, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T18:20:00Z", "account": "acc-agy", "usedPercent": 58, "resetsAt": "2026-12-30T06:00:00Z"},
        ])
        self._add_run("r-agy-hist", "t-agy608", "antigravity", "gemini-4-neon", "2026-12-28T16:00:00Z", "2026-12-28T18:20:00Z")
        self.assertEqual(self.run_cli("mark", "t-agy608", "--rank", "3", now="2026-12-28T18:20:00Z").returncode, 0)
        h_agy = self.run_cli("hook", "antigravity", now="2026-12-28T18:21:00Z", stdin=json.dumps({"invocationNum": 0, "lastUserInput": "important work"}), extra_env={"T3CODE_THREAD_ID": "t-agy608"})
        h_agy_out = json.loads(h_agy.stdout)
        self.assertEqual(h_agy_out["terminationBehavior"], "terminate")
        self.assertIn("systemMessage", h_agy_out["injectSteps"][0])
        self.assertNotIn("errorMessage", h_agy_out["injectSteps"][0])

        # First release creates a T3 run that ends up queueHeld=true (stranded behind a failed run).
        self.assertEqual(self.run_cli("release", "t-agy608", now="2026-12-28T18:21:57Z").returncode, 0)
        sends_agy = [json.loads(line) for line in self.sends_log.read_text(encoding="utf-8").splitlines()]
        first_rel_body = sends_agy[-1]["body"]
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_messages",
            message_id="m-rel-609",
            thread_id="t-agy608",
            role="user",
            created_at="2026-12-28T18:21:57Z",
            payload_json=json.dumps({"text": first_rel_body}),
        )
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_runs",
            run_id="r-rel-609",
            thread_id="t-agy608",
            provider_instance_id="antigravity",
            requested_at="2026-12-28T18:21:57Z",
            completed_at=None,
            status="queued",
            payload_json=json.dumps({"userMessageId": "m-rel-609", "queueHeld": True, "explicitQueue": True}),
        )
        # Immediate retry (only 5s later, well inside 60s window) must NOT fail with "release already in flight".
        rel_retry = self.run_cli("release", "t-agy608", now="2026-12-28T18:22:02Z")
        self.assertEqual(rel_retry.returncode, 0, rel_retry.stderr)

        # 3) A lower-ranked held chat on a roomy plan waits behind a higher-ranked held chat on that plan.
        self._write_history([
            {"at": "2026-12-28T16:00:00Z", "account": "acc-codex", "usedPercent": 10, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T18:22:00Z", "account": "acc-codex", "usedPercent": 11, "resetsAt": "2026-12-30T06:00:00Z"},
        ])
        self._add_thread("t-high-wait", "codex", "gpt-6.3-astra", "High waiting lead")
        self._add_thread("t-low-wait", "codex", "gpt-6.3-astra", "Low waiting lead")
        self.assertEqual(self.run_cli("mark", "t-high-wait", "--rank", "3", now="2026-12-28T18:22:10Z").returncode, 0)
        self.assertEqual(self.run_cli("mark", "t-low-wait", "--rank", "9", now="2026-12-28T18:22:10Z").returncode, 0)
        q_rank = json.loads((self.state_dir / "queue.json").read_text(encoding="utf-8"))
        q_rank["held"].extend([
            {
                "thread": "t-high-wait", "plan": "codex", "harness": "codex",
                "held_since": "2026-12-28T18:10:00Z", "held_since_ms": 1798481400000,
                "pending_nonce": "", "pending_max_seq": 0, "pending_sent_ms": 0,
                "messages": [{"seq": 201, "ts": "2026-12-28T18:10:00Z", "sender": "agent", "prompt": "high task", "source_id": "msg:h1"}],
            },
            {
                "thread": "t-low-wait", "plan": "codex", "harness": "codex",
                "held_since": "2026-12-28T18:10:00Z", "held_since_ms": 1798481400000,
                "pending_nonce": "", "pending_max_seq": 0, "pending_sent_ms": 0,
                "messages": [{"seq": 202, "ts": "2026-12-28T18:10:00Z", "sender": "agent", "prompt": "low task", "source_id": "msg:l1"}],
            },
        ])
        q_rank["next_seq"] = max(q_rank.get("next_seq", 1), 203)
        (self.state_dir / "queue.json").write_text(json.dumps(q_rank), encoding="utf-8")
        h_low = self.run_cli(
            "hook", "codex", now="2026-12-28T18:22:15Z",
            stdin=json.dumps({"prompt": "low follow-up"}),
            extra_env={"T3CODE_THREAD_ID": "t-low-wait"},
        )
        self.assertEqual(json.loads(h_low.stdout)["decision"], "block")

    def test_stop_release_next_off_and_explicit_stop_order_cli(self) -> None:
        # 1) Set up Coordinator, two Codex leads (rank 1 and rank 5), and two Antigravity leads (rank 1 and rank 5).
        self._add_thread("t-coord", "antigravity", "gemini-4-neon", "Coordinator", seat="Coordinator")
        self._add_thread("t-cx-hi", "codex", "gpt-6.3-astra", "Codex high")
        self._add_thread("t-cx-lo", "codex", "gpt-6.3-astra", "Codex low")
        self._add_thread("t-ag-top", "antigravity", "gemini-4-neon", "Agy top")
        self._add_thread("t-ag-hi", "antigravity", "gemini-4-neon", "Agy high")
        self._add_thread("t-ag-lo", "antigravity", "gemini-4-neon", "Agy low")
        self._write_history([
            {"at": "2026-12-28T02:00:00Z", "account": "acc-codex", "usedPercent": 10, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T06:00:00Z", "account": "acc-codex", "usedPercent": 11, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T02:00:00Z", "account": "acc-agy", "usedPercent": 40, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T06:00:00Z", "account": "acc-agy", "usedPercent": 55, "resetsAt": "2026-12-30T06:00:00Z"},
        ])
        self._add_run("r-ag-0", "t-ag-top", "antigravity", "gemini-4-neon", "2026-12-28T04:00:00Z", "2026-12-28T06:00:00Z")
        self._add_run("r-ag-1", "t-ag-hi", "antigravity", "gemini-4-neon", "2026-12-28T04:00:00Z", "2026-12-28T06:00:00Z")
        self._add_run("r-ag-2", "t-ag-lo", "antigravity", "gemini-4-neon", "2026-12-28T04:00:00Z", "2026-12-28T06:00:00Z")
        self.assertEqual(self.run_cli("mark", "t-cx-hi", "--rank", "1").returncode, 0)
        self.assertEqual(self.run_cli("mark", "t-cx-lo", "--rank", "5").returncode, 0)
        self.assertEqual(self.run_cli("mark", "t-ag-top", "--rank", "1").returncode, 0)
        self.assertEqual(self.run_cli("mark", "t-ag-hi", "--rank", "2").returncode, 0)
        self.assertEqual(self.run_cli("mark", "t-ag-lo", "--rank", "5").returncode, 0)

        # 2) `stop codex` from a plain shell (T3_ACP_MCP_NODE unset):
        #    (a) when `t3 auth session issue` fails, fails closed (exit 1, ws:auth-failed) while STILL persisting
        #        stopped_plans AND killing local detached processes carrying T3CODE_THREAD_ID for the stopped plan;
        #    (b) when `t3 auth session issue` succeeds, cancels queued runs and interrupts active runs over WS!
        ext_nomcp_env = os.environ.copy()
        ext_nomcp_env["T3CODE_THREAD_ID"] = "t-cx-lo"
        ext_nomcp = subprocess.Popen([sys.executable, "-c", "import select; select.select([], [], [])"], env=ext_nomcp_env)
        self.addCleanup(lambda: (ext_nomcp.kill(), ext_nomcp.wait()) if ext_nomcp.poll() is None else None)
        stop_no_mcp = self.run_cli("stop", "codex", extra_env={"T3_ACP_MCP_NODE": ""})
        self.assertEqual(stop_no_mcp.returncode, 1)
        self.assertIn("ws:auth-failed", stop_no_mcp.stderr)
        q_stopped = json.loads((self.state_dir / "queue.json").read_text(encoding="utf-8"))
        self.assertEqual([sp["plan"] for sp in q_stopped["stopped_plans"]], ["codex"])
        if sys.platform.startswith("linux"):
            self.assertNotEqual(ext_nomcp.wait(timeout=5), None)

        # (b) Plain-shell WS stop with active + waiting + queued runs in statev2.sqlite,
        #     running the REAL inline `node -e` WebSocket client against a local HTTP+WS server!
        import base64, hashlib, socket, struct, threading
        ws_received: list[dict] = []

        def _ws_read_frame(conn: socket.socket) -> bytes | None:
            hdr = conn.recv(2)
            if len(hdr) < 2:
                return None
            op = hdr[0] & 0x0F
            if op == 8:
                return None
            masked = (hdr[1] & 0x80) != 0
            length = hdr[1] & 0x7F
            if length == 126:
                length = struct.unpack("!H", conn.recv(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", conn.recv(8))[0]
            mask = conn.recv(4) if masked else b""
            data = bytearray()
            while len(data) < length:
                chunk = conn.recv(length - len(data))
                if not chunk:
                    return None
                data.extend(chunk)
            if masked:
                for i in range(length):
                    data[i] ^= mask[i % 4]
            return bytes(data)

        def _ws_send_text(conn: socket.socket, text: str) -> None:
            raw = text.encode("utf-8")
            if len(raw) < 126:
                conn.sendall(bytes([0x81, len(raw)]) + raw)
            else:
                conn.sendall(bytes([0x81, 126]) + struct.pack("!H", len(raw)) + raw)

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(8)
        ws_port = srv.getsockname()[1]
        stop_srv = threading.Event()

        def _serve_ws() -> None:
            srv.settimeout(0.2)
            while not stop_srv.is_set():
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                with conn:
                    req = conn.recv(4096).decode("utf-8", "replace")
                    first = req.splitlines()[0] if req else ""
                    if first.startswith("POST /api/auth/websocket-ticket"):
                        if "Bearer dummy-session-token" not in req:
                            conn.sendall(b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\n\r\n")
                        else:
                            body = b'{"ticket":"tk-1"}'
                            conn.sendall(
                                f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body
                            )
                    elif first.startswith("GET /ws?"):
                        key = ""
                        for line in req.splitlines():
                            if line.lower().startswith("sec-websocket-key:"):
                                key = line.split(":", 1)[1].strip()
                        accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
                        conn.sendall(
                            f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n".encode()
                        )
                        while True:
                            frame = _ws_read_frame(conn)
                            if frame is None:
                                break
                            msg = json.loads(frame.decode("utf-8"))
                            ws_received.append(msg)
                            _ws_send_text(conn, json.dumps({"_tag": "Exit", "id": msg["id"], "exit": {"_tag": "Success", "value": {}}}))

        srv_thread = threading.Thread(target=_serve_ws, daemon=True)
        srv_thread.start()
        self.addCleanup(lambda: (stop_srv.set(), srv.close(), srv_thread.join(timeout=2)))

        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_runs",
            run_id="r-ws-active",
            thread_id="t-cx-hi",
            provider_instance_id="codex",
            requested_at="2026-12-28T06:00:00Z",
            completed_at=None,
            status="running",
            payload_json=json.dumps({"modelSelection": {"model": "gpt-6.3-astra"}}),
        )
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_runs",
            run_id="r-ws-waiting",
            thread_id="t-cx-lo",
            provider_instance_id="codex",
            requested_at="2026-12-28T06:00:02Z",
            completed_at=None,
            status="waiting",
            payload_json=json.dumps({"modelSelection": {"model": "gpt-6.3-astra"}}),
        )
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_runs",
            run_id="r-ws-queued",
            thread_id="t-cx-hi",
            provider_instance_id="codex",
            requested_at="2026-12-28T06:00:05Z",
            completed_at=None,
            status="queued",
            payload_json=json.dumps({"modelSelection": {"model": "gpt-6.3-astra"}}),
        )
        (self.t3_home / "userdata/server-runtime.json").write_text(json.dumps({"port": ws_port}), encoding="utf-8")
        cli_links_file = self.dir / "cli-links.json"
        cli_links_file.write_text("[]", encoding="utf-8")
        fake_t3_ws_py = self.dir / "fake_t3_ws.py"
        fake_t3_ws_py.write_text(
            "import json, sys\n"
            f"log_path = {json.dumps(str(self.sends_log))}\n"
            f"links_path = {json.dumps(str(cli_links_file))}\n"
            "args = sys.argv[1:]\n"
            "if args[:3] == ['auth', 'session', 'issue']:\n"
            "    print('dummy-session-token')\n"
            "    sys.exit(0)\n"
            "if args[:3] == ['environment', 'list', '--json']:\n"
            "    print(open(links_path).read())\n"
            "    sys.exit(0)\n"
            "if len(args) == 4 and args[0] == 'thread' and args[1] == 'send' and args[3] == '-':\n"
            "    open(log_path, 'a').write(json.dumps({'thread': args[2], 'body': sys.stdin.read()}) + '\\n')\n"
            "    sys.exit(0)\n"
            "sys.exit(2)\n",
            encoding="utf-8",
        )
        fake_t3_ws = _write_fake_bin(self.dir / "fake-t3-ws", f'exec "{sys.executable}" "{fake_t3_ws_py}" "$@"')
        stop_plain_ok = self.run_cli(
            "stop", "codex", "--reason", "plain shell stop",
            extra_env={
                "T3_ACP_MCP_NODE": "",
                "PACE_CHECK_T3_BIN": str(fake_t3_ws),
            },
        )
        self.assertEqual(stop_plain_ok.returncode, 0, stop_plain_ok.stderr)
        self.assertIn("threads=2 queues=1", stop_plain_ok.stdout)
        ws_payloads = [m["payload"] for m in ws_received]
        self.assertEqual([c["type"] for c in ws_payloads], ["queued-run.cancel", "run.interrupt", "run.interrupt"])
        self.assertEqual(ws_payloads[0]["runId"], "r-ws-queued")
        self.assertEqual({ws_payloads[1]["runId"], ws_payloads[2]["runId"]}, {"r-ws-active", "r-ws-waiting"})
        self.assertTrue(ws_payloads[1]["holdQueue"] and ws_payloads[2]["holdQueue"])
        # Plain-shell stop with a reachable non-excluded linked host must fail closed (exit 1).
        cli_links_file.write_text(json.dumps([{"environmentId": "env-rem", "label": "remote-box", "status": "reachable"}]), encoding="utf-8")
        stop_plain_linked = self.run_cli("stop", "codex", extra_env={"T3_ACP_MCP_NODE": "", "PACE_CHECK_T3_BIN": str(fake_t3_ws)})
        self.assertEqual(stop_plain_linked.returncode, 1)
        self.assertIn("linked-host:remote-box", stop_plain_linked.stderr)
        cli_links_file.write_text("[]", encoding="utf-8")
        t3_store.update(self.t3_home, "orchestration_v2_projection_runs", "run_id", "r-ws-active", completed_at="2026-12-28T06:00:10Z", status="cancelled")
        t3_store.update(self.t3_home, "orchestration_v2_projection_runs", "run_id", "r-ws-waiting", completed_at="2026-12-28T06:00:10Z", status="cancelled")
        t3_store.update(self.t3_home, "orchestration_v2_projection_runs", "run_id", "r-ws-queued", completed_at="2026-12-28T06:00:10Z", status="cancelled")

        # 3) Stateful fake T3_ACP_MCP_NODE covering:
        #    - offset-sliced pagination with mutation on cancel/interrupt (discovery-before-mutation)
        #    - local lead + local delegated helper (`task_cancel` + `t3_thread_interrupt`)
        #    - reachable linked host (`env-linked`) vs excluded host (`env-skip`)
        #    - waiting `run-and-wake` scope stopped via `systemctl --user stop`
        #    - real detached child process tagged with T3CODE_THREAD_ID=t-cx-hi killed on Linux
        mcp_state = self.dir / "mcp-state.json"
        mcp_state.write_text(json.dumps({
            "local_threads": [
                {"threadId": "t-cx-hi", "providerInstanceId": "codex", "model": "gpt-6.3-astra"},
                {"threadId": "thread:delegated-task:helper-1", "providerInstanceId": "codex", "model": "gpt-6.3-astra"},
            ],
            "remote_threads": {
                "env-linked": [
                    {"threadId": "t-remote-1", "providerInstanceId": "codex", "model": "gpt-6.3-astra"},
                ],
            },
            "queues": {
                "t-cx-hi": ["q1", "q2"],
                "thread:delegated-task:helper-1": ["q3"],
                "t-remote-1": ["q4"],
            },
            "refuse_thread": "",
        }), encoding="utf-8")
        mcp_log = self.dir / "mcp-calls.jsonl"
        mcp_script = self.dir / "fake_mcp.py"
        mcp_script.write_text(
            "import json, sys\n"
            f"log_path = {json.dumps(str(mcp_log))}\n"
            f"state_path = {json.dumps(str(mcp_state))}\n"
            "args = sys.argv[1:]\n"
            "idx = args.index('acp-mcp-call')\n"
            "tool = args[idx + 1]\n"
            "payload = json.loads(args[idx + 2])\n"
            "open(log_path, 'a').write(json.dumps({'tool': tool, 'payload': payload}) + '\\n')\n"
            "st = json.loads(open(state_path).read())\n"
            "eid = payload.get('environmentId', '')\n"
            "if tool == 't3_environment_links':\n"
            "    print(json.dumps({'structuredContent': {'links': [\n"
            "        {'environmentId': 'env-skip', 'label': 'skip-host', 'status': 'reachable'},\n"
            "        {'environmentId': 'env-linked', 'label': 'linked-host', 'status': 'reachable'},\n"
            "    ]}}))\n"
            "elif tool == 't3_thread_list':\n"
            "    cur = int(payload.get('cursor') or 0)\n"
            "    arr = st['remote_threads'].get(eid, []) if eid else st['local_threads']\n"
            "    page = arr[cur:cur+1]\n"
            "    out = {'threads': page}\n"
            "    if cur + 1 < len(arr): out['nextCursor'] = cur + 1\n"
            "    print(json.dumps({'structuredContent': out}))\n"
            "elif tool == 't3_queue':\n"
            "    tid = payload['threadId']\n"
            "    if payload.get('action') == 'list':\n"
            "        cur = int(payload.get('cursor') or 0)\n"
            "        q = st['queues'].get(tid, [])\n"
            "        page = [{'queuedRunId': x} for x in q[cur:cur+1]]\n"
            "        out = {'items': page}\n"
            "        if cur + 1 < len(q): out['nextCursor'] = cur + 1\n"
            "        print(json.dumps({'structuredContent': out}))\n"
            "    elif payload.get('action') == 'cancel':\n"
            "        qid = payload['queuedRunId']\n"
            "        st['queues'][tid] = [x for x in st['queues'].get(tid, []) if x != qid]\n"
            "        open(state_path, 'w').write(json.dumps(st))\n"
            "        print(json.dumps({'structuredContent': {'ok': True}}))\n"
            "elif tool == 't3_thread_interrupt':\n"
            "    tid = payload['threadId']\n"
            "    if st.get('refuse_thread') == tid:\n"
            "        print(json.dumps({'isError': True, 'content': [{'type': 'text', 'text': 'refused'}]}))\n"
            "    else:\n"
            "        if eid:\n"
            "            st['remote_threads'][eid] = [t for t in st['remote_threads'].get(eid, []) if t['threadId'] != tid]\n"
            "        else:\n"
            "            st['local_threads'] = [t for t in st['local_threads'] if t['threadId'] != tid]\n"
            "        open(state_path, 'w').write(json.dumps(st))\n"
            "        print(json.dumps({'structuredContent': {'ok': True}}))\n"
            "else:\n"
            "    print(json.dumps({'structuredContent': {'ok': True}}))\n",
            encoding="utf-8",
        )
        fake_mcp = _write_fake_bin(self.dir / "fake-mcp", f'exec "{sys.executable}" "{mcp_script}" "$@"')
        # Fake systemctl + run-and-wake log to prove waiting run-and-wake scopes for stopped threads are stopped.
        fake_bin_dir = self.dir / "fake-bin"
        fake_bin_dir.mkdir(exist_ok=True)
        systemctl_log = self.dir / "systemctl.log"
        _write_fake_bin(
            fake_bin_dir / "systemctl",
            f'if [ "$2" = "list-units" ]; then echo "run-and-wake-test1.scope loaded active running test"; exit 0; fi\n'
            f'echo "$@" >> "{systemctl_log}"\n'
            'exit 0',
        )
        xdg_state = self.dir / "xdg-state"
        (xdg_state / "run-and-wake").mkdir(parents=True, exist_ok=True)
        (xdg_state / "run-and-wake/log.jsonl").write_text(
            json.dumps({"event": "start", "scope": "run-and-wake-test1.scope", "thread": "t-cx-hi"}) + "\n",
            encoding="utf-8",
        )
        ext_env = os.environ.copy()
        ext_env["T3CODE_THREAD_ID"] = "t-cx-hi"
        ext_proc = subprocess.Popen([sys.executable, "-c", "import select; select.select([], [], [])"], env=ext_env)
        self.addCleanup(lambda: (ext_proc.kill(), ext_proc.wait()) if ext_proc.poll() is None else None)
        stop_ok = self.run_cli(
            "stop", "codex", "--reason", "test stop",
            extra_env={
                "T3_ACP_MCP_NODE": str(fake_mcp),
                "T3_ACP_MCP_ENTRYPOINT": "",
                "PACE_CHECK_SKIP_ENVS": "skip-host",
                "XDG_STATE_HOME": str(xdg_state),
                "PATH": f"{fake_bin_dir}:{os.environ.get('PATH', '')}",
            },
        )
        self.assertEqual(stop_ok.returncode, 0, stop_ok.stderr)
        self.assertIn("Stopped codex", stop_ok.stdout)
        self.assertIn("threads=3 queues=4 run_and_wake=1", stop_ok.stdout)
        st_after = json.loads(mcp_state.read_text(encoding="utf-8"))
        self.assertEqual(st_after["local_threads"], [])
        self.assertEqual(st_after["remote_threads"]["env-linked"], [])
        self.assertEqual(st_after["queues"], {"t-cx-hi": [], "thread:delegated-task:helper-1": [], "t-remote-1": []})
        calls = [json.loads(line) for line in mcp_log.read_text(encoding="utf-8").splitlines()]
        self.assertIn("node:delegated-task:helper-1", [c["payload"]["taskId"] for c in calls if c["tool"] == "task_cancel"])
        self.assertIn(("env-linked", "t-remote-1"), [(c["payload"].get("environmentId", ""), c["payload"]["threadId"]) for c in calls if c["tool"] == "t3_thread_interrupt"])
        self.assertIn("run-and-wake-test1.scope", systemctl_log.read_text(encoding="utf-8"))
        # Detached external process carrying T3CODE_THREAD_ID must be terminated on Linux.
        if sys.platform.startswith("linux"):
            self.assertNotEqual(ext_proc.wait(timeout=5), None)

        # Tool-level JSON refusal (`isError: true` with exit 0) must fail closed (exit 1) and name the refused thread.
        mcp_state.write_text(json.dumps({
            "local_threads": [{"threadId": "t-cx-refused", "providerInstanceId": "codex", "model": "gpt-6.3-astra"}],
            "remote_threads": {},
            "queues": {},
            "refuse_thread": "t-cx-refused",
        }), encoding="utf-8")
        stop_refused = self.run_cli(
            "stop", "codex",
            extra_env={"T3_ACP_MCP_NODE": str(fake_mcp), "T3_ACP_MCP_ENTRYPOINT": ""},
        )
        self.assertEqual(stop_refused.returncode, 1)
        self.assertIn("thread:t-cx-refused", stop_refused.stderr)

        # 4) While codex is stopped: ordinary turns, routine Coordinator tasks, AND owner card answers are blocked;
        #    explicit stop orders (including `URGENT: stop ...` and agent-wrapped `Please stop ...`) pass.
        #    Pre-assigned item rank (`item:AGENT-999` rank 1) is promoted even when first turn arrives while stopped.
        self._add_thread("t-cx-new", "codex", "gpt-6.3-astra", "AGENT-999 lead")
        self.assertEqual(self.run_cli("mark", "item:AGENT-999", "--rank", "1").returncode, 0)
        self.assertEqual(self.run_cli("mark", "t-cx-hi", "--rank", "2").returncode, 0)
        h_cx_new = self.run_cli(
            "hook", "codex",
            stdin=json.dumps({"prompt": "Board item: AGENT-999\nStart lead work"}),
            extra_env={"T3CODE_THREAD_ID": "t-cx-new"},
        )
        self.assertEqual(json.loads(h_cx_new.stdout)["decision"], "block")
        h_cx_hi = self.run_cli(
            "hook", "codex",
            stdin=json.dumps({"prompt": "ordinary task"}),
            extra_env={"T3CODE_THREAD_ID": "t-cx-hi"},
        )
        self.assertEqual(json.loads(h_cx_hi.stdout)["decision"], "block")
        h_cx_lo = self.run_cli(
            "hook", "codex",
            stdin=json.dumps({"prompt": '[T3 Code: the agent in T3 thread "t-coord" sent this message, not the user.]\n\nBuild feature X'}),
            extra_env={"T3CODE_THREAD_ID": "t-cx-lo"},
        )
        self.assertEqual(json.loads(h_cx_lo.stdout)["decision"], "block")
        h_card_stopped = self.run_cli(
            "hook", "codex",
            stdin=json.dumps({"prompt": "Yes, go ahead\n(answered by Main)"}),
            extra_env={"T3CODE_THREAD_ID": "t-cx-hi"},
        )
        self.assertEqual(json.loads(h_card_stopped.stdout)["decision"], "block")
        h_stop_order = self.run_cli(
            "hook", "codex",
            stdin=json.dumps({"prompt": '[T3 Code: the agent in T3 thread "t-coord" sent this message, not the user.]\n\nURGENT: stop codex immediately'}),
            extra_env={"T3CODE_THREAD_ID": "t-cx-hi"},
        )
        self.assertEqual(h_stop_order.stdout, "")

        # 5) While codex is stopped, `release` refuses (exit 1) and `mark --top` sends nothing.
        self.assertEqual(self.run_cli("release", "t-cx-hi").returncode, 1)
        mark_top = self.run_cli("mark", "t-cx-hi", "--rank", "2", "--top")
        self.assertEqual(mark_top.returncode, 0)
        self.assertIn("is stopped", mark_top.stderr)
        self.assertFalse(self.sends_log.exists())

        # 6) Hold two Antigravity chats (lowest first), verify explicit stop order passes pace hold too, then `pace-check off`:
        #    codex (stopped) stays untouched, and antigravity releases ONLY rank 2 (t-ag-hi), leaving t-ag-lo queued.
        h_ag_lo = self.run_cli("hook", "antigravity", stdin=json.dumps({"invocationNum": 0, "lastUserInput": "ag low work"}), extra_env={"T3CODE_THREAD_ID": "t-ag-lo"})
        h_ag_hi = self.run_cli("hook", "antigravity", stdin=json.dumps({"invocationNum": 0, "lastUserInput": "ag high work"}), extra_env={"T3CODE_THREAD_ID": "t-ag-hi"})
        self.assertEqual(json.loads(h_ag_lo.stdout)["terminationBehavior"], "terminate")
        self.assertEqual(json.loads(h_ag_hi.stdout)["terminationBehavior"], "terminate")
        h_ag_stop = self.run_cli("hook", "antigravity", stdin=json.dumps({"invocationNum": 0, "lastUserInput": "Stop!"}), extra_env={"T3CODE_THREAD_ID": "t-ag-lo"})
        self.assertEqual(h_ag_stop.stdout, "{}")
        off_res = self.run_cli("off", now="2026-12-28T06:05:00Z")
        self.assertEqual(off_res.returncode, 0, off_res.stderr)
        sends_after_off = [json.loads(line) for line in self.sends_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([s["thread"] for s in sends_after_off], ["t-ag-hi"])
        self.assertEqual(self.run_cli("on").returncode, 0)

        # 7) `release-next codex` cancels ONLY older queued stop orders (requested_at <= stopped_at) on t-cx-new
        #    while preserving any newer stop order (requested_at > stopped_at), clears stopped_plans,
        #    and releases ONLY t-cx-new (promoted rank 1), leaving t-cx-hi/t-cx-lo queued.
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_messages",
            message_id="m-stale-stop",
            thread_id="t-cx-new",
            role="user",
            created_at="2026-12-28T05:59:00Z",
            payload_json=json.dumps({"text": "Stop codex now"}),
        )
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_runs",
            run_id="r-stale-stop",
            thread_id="t-cx-new",
            provider_instance_id="codex",
            requested_at="2026-12-28T05:59:01Z",
            completed_at=None,
            status="queued",
            payload_json=json.dumps({"userMessageId": "m-stale-stop"}),
        )
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_messages",
            message_id="m-fresh-stop",
            thread_id="t-cx-new",
            role="user",
            created_at="2026-12-28T06:05:59Z",
            payload_json=json.dumps({"text": "Stop codex now"}),
        )
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_runs",
            run_id="r-fresh-stop",
            thread_id="t-cx-new",
            provider_instance_id="codex",
            requested_at="2026-12-28T06:05:59Z",
            completed_at=None,
            status="queued",
            payload_json=json.dumps({"userMessageId": "m-fresh-stop"}),
        )
        ws_before_rel = len(ws_received)
        rel_next = self.run_cli(
            "release-next", "codex", now="2026-12-28T06:06:00Z",
            extra_env={
                "T3_ACP_MCP_NODE": "",
                "PACE_CHECK_T3_BIN": str(fake_t3_ws),
            },
        )
        self.assertEqual(rel_next.returncode, 0, rel_next.stderr)
        self.assertIn("t-cx-new", rel_next.stdout)
        rel_cancels = [m["payload"]["runId"] for m in ws_received[ws_before_rel:] if m["payload"]["type"] == "queued-run.cancel"]
        self.assertEqual(rel_cancels, ["r-stale-stop"])
        q_final = json.loads((self.state_dir / "queue.json").read_text(encoding="utf-8"))
        self.assertEqual(q_final["stopped_plans"], [])
        sends_final = [json.loads(line) for line in self.sends_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([s["thread"] for s in sends_final], ["t-ag-hi", "t-cx-new"])


if __name__ == "__main__":
    unittest.main()
