#!/usr/bin/env python3
"""Tests for phone-notice (dot_local/bin/executable_phone-notice, dot_t3/workflows/phone-notice.ts,
ask-owner.ts arming hook, and open-items urgent flag).

Runs against a local loopback HTTP server standing in for ntfy and local stand-in binaries for
open-items and t3. Never touches host config, state, T3, or the network.

    python3 tests/t3-workflows/test_phone_notice.py
"""
from __future__ import annotations

import datetime
import http.server
import importlib.machinery
import importlib.util
import json
import os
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
    """In-process loopback HTTP server recording ntfy POST requests."""

    def __init__(self, status: int = 200):
        self.status = status
        self.requests: list[dict] = []
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length).decode("utf-8", errors="replace")
                parent.requests.append({
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body,
                })
                self.send_response(parent.status)
                self.end_headers()
                self.wfile.write(b'{"ok":true}\n')

            def log_message(self, format, *args):
                pass

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()


class PhoneNoticeFixture:
    """Isolated temp home, config, state, fake open-items, fake t3, and recording ntfy server."""

    def __init__(self):
        self.root = Path(tempfile.mkdtemp(prefix="phone-notice-test-"))
        self.cfg_dir = self.root / "cfg"
        self.state_dir = self.root / "state"
        self.bin_dir = self.root / "bin"
        for d in (self.cfg_dir / "agent-harness", self.state_dir / "agent-ops", self.bin_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.ntfy = RecordingNtfyServer()
        self.main_url = "https://app.t3.codes/threads/env-1/main-thread-1"
        self.cfg_file = self.cfg_dir / "agent-harness/phone-notice.json"
        self.write_config()

        self.items_file = self.root / "open-items.json"
        self.items_file.write_text("[]", encoding="utf-8")
        self.open_items_exit = self.root / "open-items.exit"
        self.open_items_exit.write_text("0", encoding="utf-8")
        self.fake_open_items = self.bin_dir / "open-items"
        self.fake_open_items.write_text(
            f"#!/bin/sh\ncat '{self.items_file}'\nexit $(cat '{self.open_items_exit}')\n",
            encoding="utf-8",
        )
        self.fake_open_items.chmod(0o755)

        self.t3_log = self.root / "t3-calls.jsonl"
        self.fake_t3 = self.bin_dir / "t3"
        self.fake_t3.write_text(
            f"#!{sys.executable}\n"
            f"import json, sys\n"
            f"with open({str(self.t3_log)!r}, 'a', encoding='utf-8') as f:\n"
            f"    f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
            f"print(json.dumps({{'run': {{'id': 'pn-run-1', 'status': 'waiting'}}}}))\n",
            encoding="utf-8",
        )
        self.fake_t3.chmod(0o755)

    def write_config(self, **overrides):
        cfg = {
            "ntfyUrl": self.ntfy.url,
            "topic": "t3-questions",
            "mainUrl": self.main_url,
            "delaySec": 600,
            "quietSec": 18000,
            "enabled": True,
            **overrides,
        }
        self.cfg_file.write_text(json.dumps(cfg), encoding="utf-8")

    def set_items(self, items: list[dict], exit_code: int = 0):
        self.items_file.write_text(json.dumps(items), encoding="utf-8")
        self.open_items_exit.write_text(str(exit_code), encoding="utf-8")

    def env(self, now_ms: int | None = None, **extra) -> dict[str, str]:
        e = {
            **os.environ,
            "HOME": str(self.root),
            "XDG_CONFIG_HOME": str(self.cfg_dir),
            "XDG_STATE_HOME": str(self.state_dir),
            "PHONE_NOTICE_CONFIG": str(self.cfg_file),
            "OPEN_ITEMS_BIN": str(self.fake_open_items),
            "PHONE_NOTICE_T3_BIN": str(self.fake_t3),
        }
        for k in ("PHONE_NOTICE", "PHONE_NOTICE_NTFY_URL", "PHONE_NOTICE_TOPIC", "PHONE_NOTICE_MAIN_URL",
                  "PHONE_NOTICE_DELAY_SEC", "PHONE_NOTICE_QUIET_SEC", "PHONE_NOTICE_TOKEN", "PHONE_NOTICE_TOKEN_FILE"):
            e.pop(k, None)
        if now_ms is not None:
            e["PHONE_NOTICE_NOW_MS"] = str(now_ms)
        e.update(extra)
        return e

    def run(self, *args: str, now_ms: int | None = None, **extra) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(PHONE_NOTICE_BIN), *args],
            capture_output=True, text=True, check=False, env=self.env(now_ms=now_ms, **extra),
        )

    def t3_calls(self) -> list[list[str]]:
        if not self.t3_log.exists():
            return []
        return [json.loads(line) for line in self.t3_log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def log_rows(self) -> list[dict]:
        p = self.state_dir / "agent-ops/workflows.jsonl"
        if not p.exists():
            return []
        return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]

    def close(self):
        self.ntfy.close()
        import shutil
        shutil.rmtree(self.root, ignore_errors=True)


def make_card(run_id: str, key: str, question: str, asked_ms: int, urgent: bool = False, rec: str = "Yes.") -> dict:
    return {
        "key": f"{run_id}:decision",
        "kind": "card",
        "mover": "card",
        "question": f"{key}: {question} Recommendation: {rec}",
        "recommendation": rec,
        "runId": run_id,
        "name": "decision",
        "askedAt": iso_at(asked_ms),
        "urgent": urgent,
    }


class PhoneNoticeExampleTests(unittest.TestCase):
    """Covers all seven intent examples plus core edge cases."""

    def setUp(self):
        self.f = PhoneNoticeFixture()
        self.addCleanup(self.f.close)
        self.t0 = 1_800_000_000_000  # fixed epoch ms

    # Example 1: A new owner question answered within ten minutes sends no phone notice.
    def test_owner_question_answered_within_ten_minutes_sends_no_notice(self):
        self.f.set_items([make_card("r1", "k1", "Ship the change now? Extra context.", self.t0)])
        r_early = self.f.run("check", "--json", now_ms=self.t0 + 5 * 60_000)
        self.assertEqual(r_early.returncode, 0)
        self.assertEqual(json.loads(r_early.stdout)["outcome"], "waiting")
        self.assertEqual(len(self.f.ntfy.requests), 0)

        # Answered at +8 minutes (gone from live open-items) before +10m wake fires
        self.f.set_items([])
        r_after = self.f.run("check", "--json", now_ms=self.t0 + 11 * 60_000)
        self.assertEqual(r_after.returncode, 0)
        self.assertEqual(json.loads(r_after.stdout)["outcome"], "none")
        self.assertEqual(len(self.f.ntfy.requests), 0)

    # Example 2: Two new owner questions waiting past ten minutes send one notice saying
    # "2 questions wait for you in Main" with the first question's first sentence and a link to Main.
    def test_two_new_owner_questions_past_ten_minutes_send_one_notice_to_main(self):
        land_body = json.dumps({"repo": "example/repo", "lines": ["1. Add the search page. It replaces the old list."]})
        land_card = {
            "key": "r1:decision",
            "kind": "card",
            "mover": "card",
            "question": f"land-intent-{'a' * 64}: Approve this intent? {land_body}",
            "recommendation": "Yes: reversible.",
            "runId": "r1",
            "name": "decision",
            "askedAt": iso_at(self.t0),
            "urgent": False,
        }
        second_card = make_card("r2", "k2", "Keep the backup? Details follow.", self.t0 + 60_000)
        self.f.set_items([second_card, land_card])

        r = self.f.run("check", "--json", now_ms=self.t0 + 12 * 60_000)
        self.assertEqual(r.returncode, 0)
        out = json.loads(r.stdout)
        self.assertEqual(out["outcome"], "sent")
        self.assertEqual(out["count"], 2)
        self.assertEqual(len(self.f.ntfy.requests), 1)

        req = self.f.ntfy.requests[0]
        self.assertEqual(req["path"], "/t3-questions")
        self.assertEqual(req["headers"]["title"], "2 questions wait for you in Main")
        self.assertEqual(req["body"], "Add the search page.")
        self.assertEqual(req["headers"]["click"], self.f.main_url)
        self.assertEqual(req["headers"]["priority"], "default")

    # Example 3: An old question already notified is never repeated when a later notice goes out for newer questions.
    def test_already_notified_old_question_is_never_repeated(self):
        old_card = make_card("r-old", "photos", "Sort old photos tonight? They can wait.", self.t0)
        self.f.set_items([old_card])
        r1 = self.f.run("check", "--json", now_ms=self.t0 + 10 * 60_000)
        self.assertEqual(json.loads(r1.stdout)["outcome"], "sent")
        self.assertEqual(self.f.ntfy.requests[0]["headers"]["title"], "1 question waits for you in Main")
        self.assertEqual(self.f.ntfy.requests[0]["body"], "Sort old photos tonight?")

        # Six hours later (past 5h quiet): old card is STILL open, plus one newer card waited 10m
        t_later = self.t0 + 6 * 3600_000
        new_card = make_card("r-new", "sensor", "Replace the freezer battery? Reading dropped.", t_later - 12 * 60_000)
        self.f.set_items([old_card, new_card])
        r2 = self.f.run("check", "--json", now_ms=t_later)
        self.assertEqual(json.loads(r2.stdout)["outcome"], "sent")
        self.assertEqual(len(self.f.ntfy.requests), 2)
        self.assertEqual(self.f.ntfy.requests[1]["headers"]["title"], "1 question waits for you in Main")
        self.assertEqual(self.f.ntfy.requests[1]["body"], "Replace the freezer battery?")

        # Another 6 hours later with ONLY the same two old cards still open -> nothing sent
        r3 = self.f.run("check", "--json", now_ms=t_later + 6 * 3600_000)
        self.assertEqual(json.loads(r3.stdout)["outcome"], "none")
        self.assertEqual(len(self.f.ntfy.requests), 2)

    # Example 4: After a notice, another non-urgent question waits until the five-hour quiet window ends.
    def test_non_urgent_question_waits_for_five_hour_quiet_window(self):
        c1 = make_card("r1", "k1", "First question?", self.t0)
        self.f.set_items([c1])
        t_send1 = self.t0 + 10 * 60_000
        self.assertEqual(json.loads(self.f.run("check", "--json", now_ms=t_send1).stdout)["outcome"], "sent")

        # 1 hour after first notice: second card waited 15m -> suppressed by 5h quiet window
        t_mid = t_send1 + 3600_000
        c2 = make_card("r2", "k2", "Second question?", t_mid - 15 * 60_000)
        self.f.set_items([c1, c2])
        r_quiet = self.f.run("check", "--json", now_ms=t_mid)
        out_q = json.loads(r_quiet.stdout)
        self.assertEqual(out_q["outcome"], "suppressed-quiet")
        self.assertEqual(out_q["nextWakeMs"], t_send1 + 5 * 3600_000)
        self.assertEqual(len(self.f.ntfy.requests), 1)
        # Scheduled one durable wake for the end of the quiet window
        self.assertTrue(any("phone-notice" in c for c in self.f.t3_calls()))

        # At 4h59m still quiet; at 5h00m sends second notice
        self.assertEqual(json.loads(self.f.run("check", "--json", now_ms=t_send1 + 5 * 3600_000 - 60_000).stdout)["outcome"], "suppressed-quiet")
        self.assertEqual(len(self.f.ntfy.requests), 1)

        r_after = self.f.run("check", "--json", now_ms=t_send1 + 5 * 3600_000)
        self.assertEqual(json.loads(r_after.stdout)["outcome"], "sent")
        self.assertEqual(len(self.f.ntfy.requests), 2)
        self.assertEqual(self.f.ntfy.requests[1]["body"], "Second question?")

    # Example 5: A question marked urgent sends a phone notice immediately even during the five-hour quiet window.
    def test_urgent_question_sends_immediately_during_quiet_window(self):
        c1 = make_card("r1", "k1", "First question?", self.t0)
        self.f.set_items([c1])
        t_send1 = self.t0 + 10 * 60_000
        self.assertEqual(json.loads(self.f.run("check", "--json", now_ms=t_send1).stdout)["outcome"], "sent")

        # 30 minutes later (deep inside 5h quiet), an urgent card opens (age 2s) -> sends right away
        t_urg = t_send1 + 30 * 60_000
        c_urg = make_card("r-urg", "outage", "Approve emergency rollback? Service is down.", t_urg - 2000, urgent=True)
        self.f.set_items([c1, c_urg])
        r = self.f.run("check", "--json", now_ms=t_urg)
        out = json.loads(r.stdout)
        self.assertEqual(out["outcome"], "sent")
        self.assertTrue(out["urgent"])
        self.assertEqual(len(self.f.ntfy.requests), 2)
        req = self.f.ntfy.requests[1]
        self.assertEqual(req["headers"]["title"], "1 question waits for you in Main")
        self.assertEqual(req["headers"]["priority"], "high")
        self.assertEqual(req["body"], "Approve emergency rollback?")

    # Example 6: Agent gates, merge messages, reports, and lead steps never trigger a phone notice.
    def test_agent_gates_and_non_owner_events_never_trigger_notice(self):
        agent_gate = {
            "key": "r-ag:repair-stop-review-r1",
            "kind": "gate",
            "mover": "agent",
            "question": "Agent gate, not yours: repair findings?",
            "runId": "r-ag",
            "name": "repair-stop-review-r1",
            "askedAt": iso_at(self.t0),
            "urgent": True,
        }
        self.f.set_items([agent_gate])
        r = self.f.run("check", "--json", now_ms=self.t0 + 30 * 60_000)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(json.loads(r.stdout)["outcome"], "none")
        self.assertEqual(len(self.f.ntfy.requests), 0)

    # Example 7: Switching phone notices off stops all sends immediately without restarting T3.
    def test_switch_off_stops_all_sends_immediately(self):
        c1 = make_card("r1", "k1", "Approve deploy?", self.t0, urgent=True)
        self.f.set_items([c1])

        off_res = self.f.run("off", now_ms=self.t0 + 15 * 60_000)
        self.assertEqual(off_res.returncode, 0)

        # arm does not even call t3 when switched off
        arm_res = self.f.run("arm", "--urgent", "--run", "r1", now_ms=self.t0 + 15 * 60_000)
        self.assertEqual(arm_res.returncode, 0)
        self.assertEqual(self.f.t3_calls(), [])

        # check sends nothing and logs suppressed-off
        chk_res = self.f.run("check", "--json", now_ms=self.t0 + 15 * 60_000)
        self.assertEqual(chk_res.returncode, 0)
        self.assertEqual(json.loads(chk_res.stdout)["outcome"], "suppressed-off")
        self.assertEqual(len(self.f.ntfy.requests), 0)

        # Switching back on resumes immediately
        self.assertEqual(self.f.run("on", now_ms=self.t0 + 16 * 60_000).returncode, 0)
        chk_on = self.f.run("check", "--json", now_ms=self.t0 + 16 * 60_000)
        self.assertEqual(json.loads(chk_on.stdout)["outcome"], "sent")
        self.assertEqual(len(self.f.ntfy.requests), 1)

    def test_private_reasons_stripped_and_send_failure_retries_without_losing_card(self):
        secret_card = make_card(
            "r-sec", "k-sec",
            "Pick option A?\n--- private reasons (not for notices) ---\nInternal detail.",
            self.t0,
        )
        self.f.set_items([secret_card])
        self.f.ntfy.status = 502
        r_fail = self.f.run("check", "--json", now_ms=self.t0 + 12 * 60_000)
        self.assertEqual(r_fail.returncode, 1)
        self.assertEqual(json.loads(r_fail.stdout)["outcome"], "send-failed")
        self.assertTrue(any("retry-" in " ".join(c) for c in self.f.t3_calls()))

        # Server recovers -> card was NOT marked notified, so it now sends cleanly without private reasons
        self.f.ntfy.status = 200
        r_ok = self.f.run("check", "--json", now_ms=self.t0 + 14 * 60_000)
        self.assertEqual(r_ok.returncode, 0)
        self.assertEqual(json.loads(r_ok.stdout)["outcome"], "sent")
        last_req = self.f.ntfy.requests[-1]
        self.assertEqual(last_req["body"], "Pick option A?")
        self.assertNotIn("Internal detail", last_req["body"])

    def test_arm_coalesces_concurrent_opens_into_one_wake_key(self):
        r1 = self.f.run("arm", "--run", "r1", now_ms=self.t0 + 1000)
        r2 = self.f.run("arm", "--run", "r2", now_ms=self.t0 + 5000)
        self.assertEqual((r1.returncode, r2.returncode), (0, 0))
        # Both fall in the same minute bucket, so t3 workflow start is called only once
        self.assertEqual(len(self.f.t3_calls()), 1)

    def test_status_reports_last_24h_measures(self):
        self.f.set_items([make_card("r1", "k1", "Check status?", self.t0)])
        self.f.run("check", "--json", now_ms=self.t0 + 12 * 60_000)
        st = self.f.run("status", "--json", now_ms=int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000))
        self.assertEqual(st.returncode, 0)
        info = json.loads(st.stdout)
        self.assertTrue(info["enabled"])
        self.assertTrue(info["configured"])
        self.assertEqual(info["topic"], "t3-questions")
        self.assertEqual(info["last24h"]["sent"], 1)

    # Example 8: A second T3 environment with its own Main thread, ntfy address, and topic works without any code change.
    def test_second_t3_environment_settings_work_without_code_change(self):
        second_ntfy = RecordingNtfyServer()
        self.addCleanup(second_ntfy.close)
        second_t3_home = self.f.root / "second-t3"
        (second_t3_home / "userdata").mkdir(parents=True, exist_ok=True)
        (second_t3_home / "userdata/environment-id").write_text("22222222-3333-4444-5555-666666666666\n", encoding="utf-8")

        second_cfg = self.f.root / "second-phone-notice.json"
        second_cfg.write_text(json.dumps({
            "ntfyUrl": second_ntfy.url,
            "topic": "work-questions",
            "mainBaseUrl": "https://app.t3.codes",
            "mainThreadId": "99999999-aaaa-bbbb-cccc-dddddddddddd",
            "delaySec": 600,
            "quietSec": 18000,
            "enabled": True,
        }), encoding="utf-8")

        self.f.set_items([make_card("rw1", "kw1", "Approve the release plan? Second environment.", self.t0)])
        r = self.f.run(
            "check", "--json",
            now_ms=self.t0 + 11 * 60_000,
            PHONE_NOTICE_CONFIG=str(second_cfg),
            T3CODE_HOME=str(second_t3_home),
        )
        self.assertEqual(r.returncode, 0)
        self.assertEqual(json.loads(r.stdout)["outcome"], "sent")
        self.assertEqual(len(self.f.ntfy.requests), 0, "first environment ntfy must receive nothing")
        self.assertEqual(len(second_ntfy.requests), 1)
        req = second_ntfy.requests[0]
        self.assertEqual(req["path"], "/work-questions")
        self.assertEqual(req["headers"]["title"], "1 question waits for you in Main")
        self.assertEqual(req["body"], "Approve the release plan?")
        self.assertEqual(
            req["headers"]["click"],
            "https://app.t3.codes/threads/22222222-3333-4444-5555-666666666666/99999999-aaaa-bbbb-cccc-dddddddddddd",
        )

    def test_no_machine_thread_or_internal_address_hardcoded_in_code(self):
        for path in (PHONE_NOTICE_BIN, REPO / "dot_t3/workflows/phone-notice.ts"):
            text = path.read_text(encoding="utf-8")
            self.assertNotRegex(text, r"\.internal\.", f"internal address hardcoded in {path.name}")
            self.assertNotRegex(text, r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", f"UUID hardcoded in {path.name}")
            self.assertNotRegex(text, r"\bomarchy\b", f"machine name hardcoded in {path.name}")


class OpenItemsUrgentTests(unittest.TestCase):
    def test_open_items_exposes_urgent_flag(self):
        oi = load_module(OPEN_ITEMS_BIN, "open_items_urgent_test")
        table = oi.load_gate_movers(str(GATE_MOVERS_PATH))
        urgent_q = {
            "runId": "run-u", "name": "decision", "kind": "decision", "askedAt": "2026-12-24T00:00:00Z",
            "request": {"title": "k: Urgent?", "kind": "decision", "data": {"urgent": True, "recommendation": "Yes."}},
        }
        normal_q = {
            "runId": "run-n", "name": "decision", "kind": "decision", "askedAt": "2026-12-24T00:00:00Z",
            "request": {"title": "k: Normal?", "kind": "decision", "data": {"urgent": False, "recommendation": "Yes."}},
        }
        self.assertTrue(oi.entry(urgent_q, table)["urgent"])
        self.assertFalse(oi.entry(normal_q, table)["urgent"])


WORKFLOW_SCENARIO = r"""
runScenario(async () => {
// 1. phone-notice workflow has no standing schedule trigger
const wf = registered.find((w) => w.name === 'phone-notice');
if (!wf) fail('phone-notice workflow was not registered');
if (wf.opts.triggers && wf.opts.triggers.length > 0) fail('phone-notice must not register a standing schedule');

// 2. Stand-in phone-notice CLI recording its invocations
const dir = fs.mkdtempSync(path.join(tmpRoot, 'pn-cli-'));
const callsFile = path.join(dir, 'calls.jsonl');
const cli = path.join(dir, 'phone-notice');
fs.writeFileSync(cli, `#!${process.execPath}
const fs = require('fs');
fs.appendFileSync(${JSON.stringify(callsFile)}, JSON.stringify(process.argv.slice(2)) + '\\n');
process.stdout.write(JSON.stringify({ outcome: 'sent', count: 1 }) + '\\n');
`, { mode: 0o755 });
process.env.PHONE_NOTICE_BIN = cli;

// 3. Running phone-notice with wakeAtMs 10 minutes out calls T3.sleep and then phone-notice check --json
sleeps.length = 0;
const wakeAt = Date.now() + 600_000;
const res = await runAsync('phone-notice', { wakeAtMs: wakeAt });
same(res.result.outcome, 'sent', 'workflow returns check outcome');
if (sleeps.length !== 1) fail(`expected 1 durable sleep, got ${sleeps.length}`);
const secMatch = /^(\d+) seconds$/.exec(sleeps[0].duration);
if (!secMatch || Number(secMatch[1]) < 595 || Number(secMatch[1]) > 605) fail(`unexpected sleep duration: ${sleeps[0].duration}`);
const wfCalls = fs.readFileSync(callsFile, 'utf8').trim().split('\n').map((l) => JSON.parse(l));
same(wfCalls, [['check', '--json']], 'workflow invokes phone-notice check --json');

// 4. ask-owner arms phone-notice for decision cards (including --urgent) and owner gates, never for agent gates
fs.writeFileSync(callsFile, '');
const { makeAskOwner, shouldArmPhoneNotice } = globals.__loadHarnessFile('workflow_clients/ask-owner.ts');
same(shouldArmPhoneNotice('decision', 'card'), true, 'decision card arms');
same(shouldArmPhoneNotice(undefined, 'owner'), true, 'owner gate arms');
same(shouldArmPhoneNotice(undefined, null), true, 'unmatched gate arms');
same(shouldArmPhoneNotice(undefined, 'agent'), false, 'agent gate never arms');

const { runCommand } = globals.__loadHarnessFile('agent_check/intent-check.ts');
const { askOwner } = makeAskOwner(T3, { Effect, Schema, runCommand }, { workflow: 'test-wf' });
const owner = { run: 'r-test', threadId: '', threadSource: 'none' };

// Decision card (urgent) -> arms with --urgent
seenSteps = new Set();
await runEffectSync(askOwner('decision', { title: 'Urgent?', kind: 'decision', data: { urgent: true }, notify: false }, owner));
// Agent gate -> does NOT arm
seenSteps = new Set();
await runEffectSync(askOwner('repair-stop-review-r1', { title: 'Agent gate?', notify: false }, owner));
// Owner gate -> arms without --urgent
seenSteps = new Set();
await runEffectSync(askOwner('approve-plan', { title: 'Approve plan?', notify: false }, owner));

const armCalls = fs.readFileSync(callsFile, 'utf8').trim().split('\n').filter(Boolean).map((l) => JSON.parse(l));
same(armCalls, [
  ['arm', '--urgent', '--run', 'r-test'],
  ['arm', '--run', 'r-test'],
], 'askOwner arms decision+owner gates and skips agent gate');

console.log(JSON.stringify({ ok: true }));
});
"""


class PhoneNoticeWorkflowTests(unittest.TestCase):
    def test_workflow_sleep_and_ask_owner_arming(self):
        run_harness("phone-notice-workflow", WORKFLOW_SCENARIO)


def tearDownModule():
    node_worker.close()


if __name__ == "__main__":
    unittest.main()
