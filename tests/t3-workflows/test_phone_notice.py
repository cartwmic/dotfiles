#!/usr/bin/env python3
"""Tests for phone-notice (dot_local/bin/executable_phone-notice, ask-owner.ts urgent hook,
open-items urgent flag, watchdog check-phone-notice step, and chezmoi phoneNotice template).

    python3 tests/t3-workflows/test_phone_notice.py
"""
from __future__ import annotations

import datetime
import fcntl
import http.server
import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import node_worker  # noqa: E402
from harness_lib import REPO, run_harness  # noqa: E402

PHONE_NOTICE_BIN = REPO / "dot_local/bin/executable_phone-notice"
OPEN_ITEMS_BIN = REPO / "dot_local/bin/executable_open-items"
GATE_MOVERS_PATH = REPO / "dot_local/share/agent-harness/workflow_clients/gate-movers.json"


def load_module(path: Path, name: str):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def iso_at(ms: int) -> str:
    return datetime.datetime.fromtimestamp(ms / 1000.0, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class RecordingNtfyServer:
    def __init__(self, status: int = 200):
        self.status = status
        self.requests: list[dict] = []
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length).decode("utf-8", errors="replace")
                parent.requests.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})
                self.send_response(parent.status)
                self.end_headers()
                self.wfile.write(b'{"ok":true}\n')

            def log_message(self, format, *args):
                pass

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()


class Fixture:
    def __init__(self):
        self.root = Path(tempfile.mkdtemp(prefix="phone-notice-test-"))
        self.cfg_dir = self.root / "cfg"
        self.state_dir = self.root / "state"
        self.t3_home = self.root / "t3"
        self.bin_dir = self.root / "bin"
        for d in (self.cfg_dir / "agent-harness", self.state_dir / "agent-ops", self.t3_home / "userdata", self.bin_dir):
            d.mkdir(parents=True, exist_ok=True)
        (self.t3_home / "userdata/environment-id").write_text("env-1\n", encoding="utf-8")
        self.ntfy = RecordingNtfyServer()
        self.main_url = "https://app.t3.codes/threads/env-1/main-thread-1"
        self.cfg_file = self.cfg_dir / "agent-harness/phone-notice.json"
        self.write_config()
        self.items_file = self.root / "open-items.json"
        self.items_file.write_text("[]", encoding="utf-8")
        self.exit_file = self.root / "open-items.exit"
        self.exit_file.write_text("0", encoding="utf-8")
        self.fake_open_items = self.bin_dir / "open-items"
        self.fake_open_items.write_text(f"#!/bin/sh\ncat '{self.items_file}'\nexit $(cat '{self.exit_file}')\n", encoding="utf-8")
        self.fake_open_items.chmod(0o755)

    def write_config(self, **overrides):
        cfg = {"ntfyUrl": self.ntfy.url, "topic": "t3-questions", "mainThreadId": "main-thread-1", **overrides}
        self.cfg_file.write_text(json.dumps(cfg), encoding="utf-8")

    def set_items(self, items: list[dict], exit_code: int = 0):
        self.items_file.write_text(json.dumps(items), encoding="utf-8")
        self.exit_file.write_text(str(exit_code), encoding="utf-8")

    def run(self, *args: str, now_ms: int | None = None, **extra) -> subprocess.CompletedProcess:
        env = {
            **os.environ, "HOME": str(self.root), "XDG_CONFIG_HOME": str(self.cfg_dir),
            "XDG_STATE_HOME": str(self.state_dir), "T3CODE_HOME": str(self.t3_home),
            "PHONE_NOTICE_CONFIG": str(self.cfg_file), "OPEN_ITEMS_BIN": str(self.fake_open_items), **extra,
        }
        if now_ms is not None:
            env["PHONE_NOTICE_NOW_MS"] = str(now_ms)
        return subprocess.run([sys.executable, str(PHONE_NOTICE_BIN), *args], capture_output=True, text=True, check=False, env=env)

    def close(self):
        self.ntfy.close()
        shutil.rmtree(self.root, ignore_errors=True)


def make_card(run_id: str, key: str, question: str, asked_ms: int, urgent: bool = False, rec: str = "Yes.") -> dict:
    return {
        "key": f"{run_id}:decision", "kind": "card", "mover": "card",
        "question": f"{key}: {question} Recommendation: {rec}", "recommendation": rec,
        "runId": run_id, "name": "decision", "askedAt": iso_at(asked_ms), "urgent": urgent,
    }


class PhoneNoticeTests(unittest.TestCase):
    """Covers all eight intent examples plus help text, missing gate table, lock, and failure handling."""

    def setUp(self):
        self.f = Fixture()
        self.addCleanup(self.f.close)
        self.t0 = 1_800_000_000_000

    # Example 1: A new owner question answered within ten minutes sends no phone notice.
    def test_owner_question_answered_within_ten_minutes_sends_no_notice(self):
        self.f.set_items([make_card("r1", "k1", "Ship now? More detail.", self.t0)])
        self.assertEqual(json.loads(self.f.run("check", "--json", now_ms=self.t0 + 5 * 60_000).stdout)["outcome"], "waiting")
        self.f.set_items([])
        self.assertEqual(json.loads(self.f.run("check", "--json", now_ms=self.t0 + 11 * 60_000).stdout)["outcome"], "none")
        self.assertEqual(self.f.ntfy.requests, [])

    # Example 2: Two new owner questions waiting past ten minutes send one notice to Main.
    def test_two_new_owner_questions_past_ten_minutes_send_one_notice_to_main(self):
        land_body = json.dumps({"repo": "example/repo", "lines": ["1. Add the search page. Replaces the old list."]})
        land_card = {
            "key": "r1:decision", "kind": "card", "mover": "card", "runId": "r1", "name": "decision",
            "question": f"land-intent-{'a' * 64}: Approve this intent? {land_body}",
            "recommendation": "Yes.", "askedAt": iso_at(self.t0), "urgent": False,
        }
        self.f.set_items([make_card("r2", "k2", "Keep backup?", self.t0 + 60_000), land_card])
        r = self.f.run("check", "--json", now_ms=self.t0 + 12 * 60_000)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(json.loads(r.stdout)["outcome"], "sent")
        self.assertEqual(len(self.f.ntfy.requests), 1)
        req = self.f.ntfy.requests[0]
        self.assertEqual(req["path"], "/t3-questions")
        self.assertEqual(req["headers"]["title"], "2 questions wait for you in Main")
        self.assertEqual(req["body"], "Add the search page.")
        self.assertEqual(req["headers"]["click"], self.f.main_url)
        self.assertEqual(req["headers"]["priority"], "default")

    def test_structured_intent_and_unprefixed_colon_card_read_cleanly(self):
        structured = {
            "key": "r3:decision", "kind": "card", "mover": "card", "runId": "r3", "name": "decision",
            "card_key": f"land-intent-{'b' * 64}",
            "question": "1. Replace raw JSON titles. Keeps full terms readable.\nRepository: example/repo. Recommendation: Yes.",
            "intent": {"repo": "example/repo", "lines": ["1. Replace raw JSON titles. Keeps full terms readable."]},
            "recommendation": "Yes.", "askedAt": iso_at(self.t0), "urgent": False,
        }
        colon_card = {
            "key": "r4:decision", "kind": "card", "mover": "card", "runId": "r4", "name": "decision",
            "card_key": "battery-1",
            "question": "Urgent: replace the battery? Recommendation: Yes.",
            "recommendation": "Yes.", "askedAt": iso_at(self.t0 + 60_000), "urgent": False,
        }
        self.f.set_items([structured])
        r = self.f.run("check", "--json", now_ms=self.t0 + 12 * 60_000)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(self.f.ntfy.requests[0]["body"], "Replace raw JSON titles.")
        t_later = self.t0 + 6 * 3600_000
        colon_card["askedAt"] = iso_at(t_later - 12 * 60_000)
        self.f.set_items([colon_card])
        r2 = self.f.run("check", "--json", now_ms=t_later)
        self.assertEqual(r2.returncode, 0)
        self.assertEqual(self.f.ntfy.requests[1]["body"], "Urgent: replace the battery?")
        r3 = self.f.run("check", "--json", "--urgent", "--key", "r5:decision",
                        "--question", "Homelab: delete the old backups? Recommendation: Yes.", now_ms=t_later + 60_000)
        self.assertEqual(r3.returncode, 0)
        self.assertEqual(self.f.ntfy.requests[2]["body"], "Homelab: delete the old backups?")
        r4 = self.f.run("check", "--json", "--urgent", "--key", "r6:decision",
                        "--card-key", "rollback-20261225-1",
                        "--question", "dotfiles: roll back now? Recommendation: Yes.", now_ms=t_later + 120_000)
        self.assertEqual(r4.returncode, 0)
        self.assertEqual(self.f.ntfy.requests[3]["body"], "dotfiles: roll back now?")
        r5 = self.f.run("check", "--json", "--urgent", "--key", "r7:approve-plan",
                        "--kind", "gate",
                        "--question", "dotfiles: deploy the fix?", now_ms=t_later + 180_000)
        self.assertEqual(r5.returncode, 0)
        self.assertEqual(self.f.ntfy.requests[4]["body"], "dotfiles: deploy the fix?")

    def test_formatted_routine_card_sends_question_not_background(self):
        formatted = {
            "key": "r5:decision", "kind": "card", "mover": "card", "runId": "r5", "name": "decision",
            "card_key": "check-daily-1",
            "question": (
                "This check makes sure nothing you asked for is forgotten.\n\n"
                "**Should the check read everything once a day?**\n\n"
                "- **Yes:** Read once a day.\n- **No:** Keep hourly.\n- **Advice:** Yes."
            ),
            "recommendation": "Yes.", "askedAt": iso_at(self.t0), "urgent": False,
        }
        self.f.set_items([formatted])
        r = self.f.run("check", "--json", now_ms=self.t0 + 12 * 60_000)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(self.f.ntfy.requests[0]["body"], "Should the check read everything once a day?")

    # Example 3: An old question already notified is never repeated.
    def test_already_notified_old_question_is_never_repeated(self):
        old_card = make_card("r-old", "photos", "Sort old photos? Can wait.", self.t0)
        self.f.set_items([old_card])
        self.assertEqual(json.loads(self.f.run("check", "--json", now_ms=self.t0 + 10 * 60_000).stdout)["outcome"], "sent")

        t_later = self.t0 + 6 * 3600_000
        new_card = make_card("r-new", "sensor", "Replace battery? Low.", t_later - 12 * 60_000)
        self.f.set_items([old_card, new_card])
        self.assertEqual(json.loads(self.f.run("check", "--json", now_ms=t_later).stdout)["outcome"], "sent")
        self.assertEqual(self.f.ntfy.requests[1]["headers"]["title"], "1 question waits for you in Main")
        self.assertEqual(self.f.ntfy.requests[1]["body"], "Replace battery?")

        self.assertEqual(json.loads(self.f.run("check", "--json", now_ms=t_later + 6 * 3600_000).stdout)["outcome"], "none")
        self.assertEqual(len(self.f.ntfy.requests), 2)

    # Example 4: After a notice, another non-urgent question waits for the fixed five-hour quiet window.
    def test_non_urgent_question_waits_for_five_hour_quiet_window(self):
        c1 = make_card("r1", "k1", "First?", self.t0)
        t_send1 = self.t0 + 10 * 60_000
        self.f.set_items([c1])
        self.assertEqual(json.loads(self.f.run("check", "--json", now_ms=t_send1).stdout)["outcome"], "sent")

        c2 = make_card("r2", "k2", "Second?", t_send1 + 60_000)
        self.f.set_items([c1, c2])
        self.assertEqual(json.loads(self.f.run("check", "--json", now_ms=t_send1 + 3600_000).stdout)["outcome"], "suppressed-quiet")
        self.assertEqual(json.loads(self.f.run("check", "--json", now_ms=t_send1 + 5 * 3600_000 - 1_000).stdout)["outcome"], "suppressed-quiet")
        self.assertEqual(len(self.f.ntfy.requests), 1)
        self.assertEqual(json.loads(self.f.run("check", "--json", now_ms=t_send1 + 5 * 3600_000).stdout)["outcome"], "sent")
        self.assertEqual(self.f.ntfy.requests[1]["body"], "Second?")

    # Example 5: An urgent question sends immediately even during quiet and batches already-overdue cards.
    def test_urgent_question_sends_immediately_during_quiet_window(self):
        c1 = make_card("r1", "k1", "First?", self.t0)
        t_send1 = self.t0 + 10 * 60_000
        self.f.set_items([c1])
        self.assertEqual(json.loads(self.f.run("check", "--json", now_ms=t_send1).stdout)["outcome"], "sent")

        t_urg = t_send1 + 30 * 60_000
        c_ord = make_card("r-ord", "ord", "Overdue ordinary question?", t_urg - 15 * 60_000)
        self.f.set_items([c1, c_ord])
        r_urg = self.f.run("check", "--json", "--urgent", "--key", "r-urg:decision",
                           "--question", "outage: Approve rollback? Service down. Recommendation: Yes.", now_ms=t_urg)
        self.assertEqual(json.loads(r_urg.stdout)["outcome"], "sent")
        self.assertEqual(self.f.ntfy.requests[1]["headers"]["title"], "2 questions wait for you in Main")
        self.assertEqual(self.f.ntfy.requests[1]["headers"]["priority"], "high")
        self.assertEqual(self.f.ntfy.requests[1]["body"], "Approve rollback?")

        c_urg = make_card("r-urg", "outage", "Approve rollback? Service down.", t_urg, urgent=True)
        self.f.set_items([c1, c_ord, c_urg])
        self.assertEqual(json.loads(self.f.run("check", "--json", now_ms=t_urg + 600_000).stdout)["outcome"], "none")
        self.assertEqual(len(self.f.ntfy.requests), 2)

    # Example 6: Agent gates and unknown-table gates never notify; decision cards still send when gate table is missing.
    def test_agent_gates_and_non_owner_events_never_trigger_notice(self):
        agent_gate = {"key": "r-a:repair", "kind": "gate", "mover": "agent", "question": "Agent gate?", "askedAt": iso_at(self.t0), "urgent": True}
        unknown_gate = {"key": "r-u:repair", "kind": "gate", "mover": "unknown", "question": "Unknown gate?", "askedAt": iso_at(self.t0), "urgent": True}
        self.f.set_items([agent_gate, unknown_gate], exit_code=2)
        self.assertEqual(json.loads(self.f.run("check", "--json", now_ms=self.t0 + 30 * 60_000).stdout)["outcome"], "none")
        self.assertEqual(self.f.ntfy.requests, [])

        # Decision card still notifies under exit 2 while unknown gate stays excluded
        card = make_card("r-c", "k-c", "Approve change?", self.t0)
        self.f.set_items([agent_gate, unknown_gate, card], exit_code=2)
        out = json.loads(self.f.run("check", "--json", now_ms=self.t0 + 30 * 60_000).stdout)
        self.assertEqual((out["outcome"], out["count"]), ("sent", 1))
        self.assertEqual(self.f.ntfy.requests[0]["body"], "Approve change?")

    # Example 7: Switching phone notices off stops all sends immediately without restarting T3.
    def test_switch_off_stops_all_sends_immediately(self):
        self.f.set_items([make_card("r1", "k1", "Deploy?", self.t0, urgent=True)])
        self.assertEqual(self.f.run("off").returncode, 0)
        self.assertEqual(json.loads(self.f.run("check", "--json", now_ms=self.t0 + 15 * 60_000).stdout)["outcome"], "suppressed-off")
        self.assertEqual(self.f.ntfy.requests, [])
        self.assertEqual(self.f.run("on").returncode, 0)
        self.assertEqual(json.loads(self.f.run("check", "--json", now_ms=self.t0 + 16 * 60_000).stdout)["outcome"], "sent")

    # Example 8: A second T3 environment works with only its own three-key config file and no code change.
    def test_second_t3_environment_settings_work_without_code_change(self):
        second_ntfy = RecordingNtfyServer()
        self.addCleanup(second_ntfy.close)
        second_t3 = self.f.root / "second-t3"
        (second_t3 / "userdata").mkdir(parents=True, exist_ok=True)
        (second_t3 / "userdata/environment-id").write_text("22222222-3333-4444-5555-666666666666\n", encoding="utf-8")
        second_cfg = self.f.root / "second.json"
        second_cfg.write_text(json.dumps({
            "ntfyUrl": second_ntfy.url, "topic": "work-questions",
            "mainThreadId": "99999999-aaaa-bbbb-cccc-dddddddddddd",
        }), encoding="utf-8")

        self.f.set_items([make_card("rw1", "kw1", "Approve release?", self.t0)])
        r = self.f.run("check", "--json", now_ms=self.t0 + 11 * 60_000, PHONE_NOTICE_CONFIG=str(second_cfg), T3CODE_HOME=str(second_t3))
        self.assertEqual(json.loads(r.stdout)["outcome"], "sent")
        self.assertEqual(self.f.ntfy.requests, [])
        req = second_ntfy.requests[0]
        self.assertEqual(req["path"], "/work-questions")
        self.assertEqual(req["headers"]["click"], "https://app.t3.codes/threads/22222222-3333-4444-5555-666666666666/99999999-aaaa-bbbb-cccc-dddddddddddd")

    def test_help_names_settings_file_and_three_keys_without_private_names(self):
        r = self.f.run("--help")
        self.assertEqual(r.returncode, 0)
        for token in ("phone-notice.json", "ntfyUrl", "topic", "mainThreadId", "https://ntfy.example"):
            self.assertIn(token, r.stdout)
        self.assertNotRegex(r.stdout, r"\.internal\.|\bomarchy\b|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

    def test_non_blocking_lock_private_reasons_failure_status_and_open_items_urgent(self):
        lock_file = self.f.state_dir / "agent-ops/phone-notice.lock"
        with lock_file.open("a+", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                r_busy = self.f.run("check", "--json", now_ms=self.t0)
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        self.assertEqual((r_busy.returncode, json.loads(r_busy.stdout)["outcome"]), (0, "busy"))

        self.f.set_items([make_card("r-s", "ks", "Pick A?\n--- private reasons (not for notices) ---\nSecret.", self.t0)])
        self.f.ntfy.status = 502
        self.assertEqual(self.f.run("check", "--json", now_ms=self.t0 + 12 * 60_000).returncode, 1)
        self.f.ntfy.status = 200
        self.assertEqual(json.loads(self.f.run("check", "--json", now_ms=self.t0 + 22 * 60_000).stdout)["outcome"], "sent")
        self.assertEqual(self.f.ntfy.requests[-1]["body"], "Pick A?")
        now_real = int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000)
        st = json.loads(self.f.run("status", "--json", now_ms=now_real).stdout)
        self.assertEqual((st["last24h"]["sent"], st["last24h"]["send-failed"]), (1, 1))

        oi = load_module(OPEN_ITEMS_BIN, "open_items_urgent_test")
        table = oi.load_gate_movers(str(GATE_MOVERS_PATH))
        urg_q = {"runId": "ru", "name": "decision", "kind": "decision", "askedAt": iso_at(self.t0),
                 "request": {"title": "u: Urgent?", "kind": "decision", "data": {"urgent": True, "recommendation": "Yes."}}}
        self.assertTrue(oi.entry(urg_q, table)["urgent"])
        text = PHONE_NOTICE_BIN.read_text(encoding="utf-8")
        self.assertNotRegex(text, r"\.internal\.|\bomarchy\b|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


WORKFLOW_SCENARIO = r"""
runScenario(async () => {
const dir = fs.mkdtempSync(path.join(tmpRoot, 'pn-cli-'));
const callsFile = path.join(dir, 'calls.jsonl');
const cli = path.join(dir, 'phone-notice');
fs.writeFileSync(cli, `#!${process.execPath}
const fs = require('fs');
fs.appendFileSync(${JSON.stringify(callsFile)}, JSON.stringify(process.argv.slice(2)) + '\\n');
process.stdout.write(JSON.stringify({ outcome: 'sent' }) + '\\n');
`, { mode: 0o755 });
process.env.PHONE_NOTICE_BIN = cli;

const { makeAskOwner, sendToThread } = globals.__loadHarnessFile('workflow_clients/ask-owner.ts');
const { runCommand } = globals.__loadHarnessFile('agent_check/intent-check.ts');
const { askOwner, notifyRunEnd, noteRow } = makeAskOwner(T3, { Effect, Schema, runCommand }, { workflow: 'decision' });
const owner = { run: 'r-test', threadId: '', threadSource: 'none' };

seenSteps = new Set();
await runEffectSync(Effect.gen(function* () { return yield* notifyRunEnd(owner, { outcome: 'merged', summary: 'Merged.' }); }));
await sendToThread(async () => ({ code: 0, stdout: '', stderr: '' }), 'thread-1', 'Report.');
noteRow(owner, 'lead-step', { detail: 'step' });
seenSteps = new Set();
await runEffectSync(askOwner('decision', { title: 'k: Normal?', kind: 'decision', notify: false }, owner));
seenSteps = new Set();
await runEffectSync(askOwner('repair-stop-review-r1', { title: 'Agent gate?', data: { urgent: true }, notify: false }, owner));
same(fs.existsSync(callsFile), false, 'non-urgent cards, agent gates, merge notices, reports, and lead steps never call phone-notice');

seenSteps = new Set();
await runEffectSync(askOwner('decision', { title: 'k: Urgent?\n--- private reasons (not for notices) ---\nHidden', kind: 'decision', data: { urgent: true }, notify: false }, owner));
seenSteps = new Set();
await runEffectSync(askOwner('decision', { title: 'dotfiles: roll back now? Recommendation: Yes.', kind: 'decision', data: { urgent: true, key: 'rollback-20261225-1' }, notify: false }, owner));
seenSteps = new Set();
await runEffectSync(askOwner('approve-plan', { title: 'dotfiles: deploy now?', data: { urgent: true }, notify: false }, owner));
const calls = fs.readFileSync(callsFile, 'utf8').trim().split('\n').map((l) => JSON.parse(l));
same(calls, [
  ['check', '--json', '--urgent', '--key', 'r-test:decision', '--question', 'k: Urgent?'],
  ['check', '--json', '--urgent', '--key', 'r-test:decision', '--question', 'dotfiles: roll back now? Recommendation: Yes.', '--card-key', 'rollback-20261225-1'],
  ['check', '--json', '--urgent', '--key', 'r-test:approve-plan', '--question', 'dotfiles: deploy now?', '--kind', 'gate'],
], 'urgent decision passes card key and urgent owner gate passes gate kind');
console.log(JSON.stringify({ ok: true }));
});
"""


class PhoneNoticeWorkflowTests(unittest.TestCase):
    def test_ask_owner_urgent_hook_only_fires_on_urgent_owner_questions(self):
        run_harness("phone-notice-ask-owner", WORKFLOW_SCENARIO)

    def test_watchdog_runs_phone_notice_check_when_installed(self):
        f = Fixture()
        self.addCleanup(f.close)
        t0 = 1_800_000_000_000
        f.set_items([
            make_card("r1", "k1", "First waiting?", t0),
            make_card("r2", "k2", "Second waiting?", t0 + 60_000),
        ])
        scenario = f"""
runScenario(async () => {{
  process.env.PHONE_NOTICE_BIN = {json.dumps(str(PHONE_NOTICE_BIN))};
  process.env.PHONE_NOTICE_CONFIG = {json.dumps(str(f.cfg_file))};
  process.env.OPEN_ITEMS_BIN = {json.dumps(str(f.fake_open_items))};
  process.env.XDG_STATE_HOME = {json.dumps(str(f.state_dir))};
  process.env.T3CODE_HOME = {json.dumps(str(f.t3_home))};
  process.env.PHONE_NOTICE_NOW_MS = {json.dumps(str(t0 + 15 * 60_000))};
  const zero = Object.fromEntries(['errorsLastHour','workflowFailures','crashedRuns','notifyFailures','traceErrors','planeSyncFailures','planeSyncStale','linksExpiring','missedWakes','incompleteApprovals','stalledThreads','sourceErrors','readbackFailures','cardReadbackFailures','cardNoticeFailures'].map(k => [k, 0]));
  script.replayJournal = {{
    'scan-recent-logs': {{...zero, enabled:true, mainAlerts:0, candidateCount:0, details:'ok', failureIds:[], stuck:[], quietItems:[], completeScan:true}},
  }};
  await runAsync('watchdog-hourly', {{}});
  console.log(JSON.stringify({{ ok: true }}));
}});
"""
        run_harness("phone-notice-watchdog-step", scenario)
        self.assertEqual(len(f.ntfy.requests), 1, "watchdog-hourly must invoke phone-notice check")
        self.assertEqual(f.ntfy.requests[0]["headers"]["title"], "2 questions wait for you in Main")
        self.assertEqual(f.ntfy.requests[0]["body"], "First waiting?")

    def test_chezmoi_template_renders_phone_notice_json_only_when_data_key_present(self):
        if not shutil.which("chezmoi"):
            self.skipTest("chezmoi not installed")
        tmpl = REPO / "dot_config/private_agent-harness/private_phone-notice.json.tmpl"
        with tempfile.TemporaryDirectory(prefix="pn-chezmoi-") as td:
            cfg = Path(td) / "chezmoi.yaml"
            cfg.write_text(
                "data:\n  profile: personal\n  phoneNotice:\n"
                "    ntfyUrl: https://ntfy.example\n    topic: t3-questions\n    mainThreadId: thread-123\n",
                encoding="utf-8",
            )
            r = subprocess.run(
                ["chezmoi", "execute-template", "--config", str(cfg), "--source", str(REPO)],
                input=tmpl.read_text(encoding="utf-8"), capture_output=True, text=True, check=False,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            parsed = json.loads(r.stdout)
            self.assertEqual(parsed, {"mainThreadId": "thread-123", "ntfyUrl": "https://ntfy.example", "topic": "t3-questions"})


def tearDownModule():
    node_worker.close()


if __name__ == "__main__":
    unittest.main()
