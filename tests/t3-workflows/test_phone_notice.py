#!/usr/bin/env python3
"""Tests for phone-notice (dot_local/bin/executable_phone-notice, dot_t3/workflows/phone-notice.ts,
ask-owner.ts arming hook, open-items urgent flag, and fleet-view job filter).

Runs against a local loopback HTTP server standing in for ntfy and local stand-in binaries for
open-items and t3. Never touches host config, state, T3, or the network.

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
FLEET_VIEW_BIN = REPO / "dot_local/bin/executable_fleet-view"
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


def parse_t3_start(call: list[str]) -> tuple[str, dict]:
    key = call[call.index("--key") + 1]
    payload = json.loads(call[call.index("--input") + 1])
    return key, payload


class PhoneNoticePureTests(unittest.TestCase):
    """Pure in-process tests for evaluate, format_notice, question_first_sentence, is_owner_item, and backoff."""

    @classmethod
    def setUpClass(cls):
        cls.pn = load_module(PHONE_NOTICE_BIN, "phone_notice_pure_test")

    def test_is_owner_item_filters_agent_and_unknown_gates(self):
        t0 = 1_800_000_000_000
        self.assertTrue(self.pn.is_owner_item(make_card("r1", "k1", "Approve?", t0)))
        self.assertTrue(self.pn.is_owner_item({"key": "r2:gate", "kind": "gate", "mover": "owner"}))
        self.assertTrue(self.pn.is_owner_item({"key": "r3:gate", "kind": "gate", "mover": None}))
        self.assertFalse(self.pn.is_owner_item({"key": "r4:gate", "kind": "gate", "mover": "agent"}))
        self.assertFalse(self.pn.is_owner_item({"key": "r5:gate", "kind": "gate", "mover": "unknown"}))
        # Decision card stays eligible even when gate table is unavailable
        self.assertTrue(self.pn.is_owner_item({"key": "r6:decision", "kind": "card", "mover": "unknown"}))

    def test_evaluate_urgent_during_quiet_leaves_ordinary_ready_card_for_rollover(self):
        t0 = 1_800_000_000_000
        cfg = {"delaySec": 600, "quietSec": 18000}
        st = {"version": 1, "quietUntilMs": t0 + 4 * 3600_000, "retryCount": 0, "notifiedKeys": {}}
        normal = make_card("r-norm", "norm", "Normal question?", t0 - 15 * 60_000)
        urgent = make_card("r-urg", "urg", "Urgent outage?", t0 - 2_000, urgent=True)

        plan = self.pn.evaluate([normal, urgent], st, t0, cfg)
        self.assertEqual(plan["action"], "send")
        self.assertTrue(plan["urgent"])
        self.assertEqual([it["key"] for it in plan["batch"]], ["r-urg:decision"])
        self.assertEqual(plan["nextWakeMs"], t0 + 18000 * 1000)

    def test_evaluate_batching_order_and_pruning(self):
        t0 = 1_800_000_000_000
        cfg = {"delaySec": 600, "quietSec": 18000}
        old_closed = {"closed-old:decision": t0 - 15 * 86400 * 1000}
        open_notified = {"still-open:decision": t0 - 30 * 86400 * 1000}
        st = {"version": 1, "quietUntilMs": 0, "retryCount": 0, "notifiedKeys": {**old_closed, **open_notified}}
        c_open = make_card("still-open", "k0", "Old card?", t0 - 30 * 86400 * 1000)
        c_late = make_card("r2", "k2", "Second?", t0 - 11 * 60_000)
        c_early = make_card("r1", "k1", "First? More text.", t0 - 15 * 60_000)
        c_young = make_card("r3", "k3", "Too young?", t0 - 2 * 60_000)

        plan = self.pn.evaluate([c_open, c_late, c_early, c_young], st, t0, cfg)
        self.assertEqual(plan["action"], "send")
        self.assertEqual([it["key"] for it in plan["batch"]], ["r1:decision", "r2:decision"])
        self.assertIn("still-open:decision", plan["state"]["notifiedKeys"])
        self.assertNotIn("closed-old:decision", plan["state"]["notifiedKeys"])
        title, body = self.pn.format_notice(plan["batch"])
        self.assertEqual(title, "2 questions wait for you in Main")
        self.assertEqual(body, "First?")

    def test_retry_backoff_is_bounded_and_never_stops(self):
        self.assertEqual([self.pn.retry_backoff_sec(i) for i in range(1, 8)], [120, 300, 900, 1800, 3600, 3600, 3600])


class PhoneNoticeExampleTests(unittest.TestCase):
    """Covers all eight intent examples plus core edge cases."""

    def setUp(self):
        self.f = PhoneNoticeFixture()
        self.addCleanup(self.f.close)
        self.t0 = 1_800_000_000_000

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

        # 30 minutes later (deep inside 5h quiet), an ordinary ready card AND an urgent card exist:
        # urgent sends immediately WITHOUT sweeping the ordinary card into the urgent push
        t_urg = t_send1 + 30 * 60_000
        c_ord = make_card("r-ord", "ord", "Ordinary waiting question?", t_urg - 15 * 60_000)
        c_urg = make_card("r-urg", "outage", "Approve emergency rollback? Service is down.", t_urg - 2000, urgent=True)
        self.f.set_items([c1, c_ord, c_urg])
        r = self.f.run("check", "--json", now_ms=t_urg)
        out = json.loads(r.stdout)
        self.assertEqual(out["outcome"], "sent")
        self.assertTrue(out["urgent"])
        self.assertEqual(out["count"], 1)
        self.assertEqual(len(self.f.ntfy.requests), 2)
        req = self.f.ntfy.requests[1]
        self.assertEqual(req["headers"]["title"], "1 question waits for you in Main")
        self.assertEqual(req["headers"]["priority"], "high")
        self.assertEqual(req["body"], "Approve emergency rollback?")

        # Ordinary card still delivers when the quiet window ends
        r_after = self.f.run("check", "--json", now_ms=t_urg + 5 * 3600_000)
        self.assertEqual(json.loads(r_after.stdout)["outcome"], "sent")
        self.assertEqual(self.f.ntfy.requests[2]["body"], "Ordinary waiting question?")

    # Example 6: Agent gates, unknown-table gates, merge messages, reports, and lead steps never trigger a phone notice.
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
        unknown_gate = {
            "key": "r-unk:repair-stop-review-r2",
            "kind": "gate",
            "mover": "unknown",
            "question": "Gate with missing table?",
            "runId": "r-unk",
            "name": "repair-stop-review-r2",
            "askedAt": iso_at(self.t0),
            "urgent": False,
        }
        # Simulate open-items returning exit 2 (missing gate table) with only agent/unknown gates
        self.f.set_items([agent_gate, unknown_gate], exit_code=2)
        r = self.f.run("check", "--json", now_ms=self.t0 + 30 * 60_000)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(json.loads(r.stdout)["outcome"], "none")
        self.assertEqual(len(self.f.ntfy.requests), 0)

        # Adding a decision card under exit 2 still delivers the card while ignoring the unknown gate
        card = make_card("r-card", "k1", "Approve change?", self.t0)
        self.f.set_items([agent_gate, unknown_gate, card], exit_code=2)
        r2 = self.f.run("check", "--json", now_ms=self.t0 + 30 * 60_000)
        self.assertEqual(json.loads(r2.stdout)["outcome"], "sent")
        self.assertEqual(json.loads(r2.stdout)["count"], 1)
        self.assertEqual(self.f.ntfy.requests[0]["body"], "Approve change?")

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

        # Switching back on resumes immediately and schedules a catch-up check for waiting items
        self.assertEqual(self.f.run("on", now_ms=self.t0 + 16 * 60_000).returncode, 0)
        self.assertTrue(any("on-" in " ".join(c) for c in self.f.t3_calls()), "on must arm a catch-up check")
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

    def test_missing_main_url_is_unconfigured_and_sends_nothing(self):
        self.f.write_config(mainUrl="")
        self.f.set_items([make_card("r1", "k1", "Missing link?", self.t0)])
        st = json.loads(self.f.run("status", "--json", now_ms=self.t0 + 15 * 60_000).stdout)
        self.assertFalse(st["configured"])
        chk = self.f.run("check", "--json", now_ms=self.t0 + 15 * 60_000)
        self.assertEqual(chk.returncode, 0)
        self.assertEqual(json.loads(chk.stdout)["outcome"], "unconfigured")
        self.assertEqual(len(self.f.ntfy.requests), 0)

    def test_arm_during_quiet_coalesces_to_quiet_end_key(self):
        self.f.set_items([make_card("r0", "k0", "Initial?", self.t0)])
        t_send = self.t0 + 10 * 60_000
        self.assertEqual(json.loads(self.f.run("check", "--json", now_ms=t_send).stdout)["outcome"], "sent")
        r1 = self.f.run("arm", "--run", "r1", now_ms=t_send + 60_000)
        r2 = self.f.run("arm", "--run", "r2", now_ms=t_send + 120_000)
        self.assertEqual((r1.returncode, r2.returncode), (0, 0))
        keys = [parse_t3_start(c)[0] for c in self.f.t3_calls()]
        self.assertEqual(len(set(keys)), 1, "quiet-window arms share one quiet-end wake key")

    def test_status_reports_last_24h_measures_and_check_logs_run_and_duration(self):
        self.f.set_items([make_card("r1", "k1", "Check status?", self.t0)])
        self.f.run("check", "--json", "--run", "wake-999", now_ms=self.t0 + 12 * 60_000)
        rows = self.f.log_rows()
        sent_rows = [r for r in rows if r.get("outcome") == "sent"]
        self.assertEqual(len(sent_rows), 1)
        self.assertEqual(sent_rows[0]["run"], "wake-999")
        self.assertIsInstance(sent_rows[0].get("durationMs"), int)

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


class OpenItemsAndFleetViewTests(unittest.TestCase):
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

    def test_fleet_view_excludes_sleeping_phone_notice_runs_from_jobs(self):
        fv = load_module(FLEET_VIEW_BIN, "fleet_view_phone_notice_test")
        now = datetime.datetime(2026, 12, 25, 1, 0, 0, tzinfo=datetime.timezone.utc)
        data = {
            "db": {
                **fv.NO_DB,
                "active_runs": [
                    {"runId": "pn-1", "workflow": "phone-notice", "status": "running", "input": {}},
                    {"runId": "dec-1", "workflow": "decision", "status": "running", "input": {}},
                    {"runId": "rev-1", "workflow": "review", "status": "running", "input": {"pr": 1}},
                ],
            },
            "entries": [],
            "merged": [],
            "opened": [],
            "refused": [],
            "alerts": [],
            "notes": [],
            "paused_since": {},
            "request_line": {},
            "errors": {},
        }
        view = fv.gather_view(data, now)
        jobs_group = next(g for g in view["groups"] if g["key"] == "jobs")
        self.assertEqual(jobs_group["count"], 1)
        self.assertFalse(any("phone-notice" in item for item in jobs_group["items"]))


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

// 3. Running phone-notice with wakeAtMs, wakeKey, expectRun calls T3.sleep and forwards flags
sleeps.length = 0;
const wakeAt = Date.now() + 600_000;
const res = await runAsync('phone-notice', { wakeAtMs: wakeAt, wakeKey: 'wake-42', expectRun: 'r-u1', expectAttempt: 1 });
same(res.result.outcome, 'sent', 'workflow returns check outcome');
if (sleeps.length !== 1) fail(`expected 1 durable sleep, got ${sleeps.length}`);
const secMatch = /^(\d+) seconds$/.exec(sleeps[0].duration);
if (!secMatch || Number(secMatch[1]) < 595 || Number(secMatch[1]) > 605) fail(`unexpected sleep duration: ${sleeps[0].duration}`);
const wfCalls = fs.readFileSync(callsFile, 'utf8').trim().split('\n').map((l) => JSON.parse(l));
same(wfCalls, [['check', '--json', '--run', 'wake-42', '--expect-run', 'r-u1', '--expect-attempt', '1']], 'workflow forwards wake metadata');

// 4. ask-owner arms phone-notice for decision cards and owner gates, never for agent/unknown gates,
//    merge/run-end notices, reports, or lead step notes.
fs.writeFileSync(callsFile, '');
const { makeAskOwner, shouldArmPhoneNotice, sendToThread } = globals.__loadHarnessFile('workflow_clients/ask-owner.ts');
same(shouldArmPhoneNotice('decision', 'card'), true, 'decision card arms');
same(shouldArmPhoneNotice('decision', 'unknown'), true, 'decision card arms even if gate table missing');
same(shouldArmPhoneNotice(undefined, 'owner'), true, 'owner gate arms');
same(shouldArmPhoneNotice(undefined, null), true, 'unmatched gate arms when table loaded');
same(shouldArmPhoneNotice(undefined, 'agent'), false, 'agent gate never arms');
same(shouldArmPhoneNotice(undefined, 'unknown'), false, 'unknown-table gate never arms');

const { runCommand } = globals.__loadHarnessFile('agent_check/intent-check.ts');
const { askOwner, notifyRunEnd, noteRow } = makeAskOwner(T3, { Effect, Schema, runCommand }, { workflow: 'test-wf' });
const owner = { run: 'r-test', threadId: '', threadSource: 'none' };

// Merge message / run-end notice, report send, and lead step row MUST NOT arm phone-notice
seenSteps = new Set();
await runEffectSync(Effect.gen(function* () { return yield* notifyRunEnd(owner, { outcome: 'merged', summary: 'PR merged.' }); }));
await sendToThread(async () => ({ code: 0, stdout: '', stderr: '' }), 'thread-1', 'Lead status report.');
noteRow(owner, 'lead-step-done', { detail: 'step complete' });
same(fs.readFileSync(callsFile, 'utf8').trim(), '', 'merge notices, reports, and lead steps never arm phone-notice');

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
if (armCalls.length !== 2) fail('expected 2 arm calls, got ' + armCalls.length);
same(armCalls[0].slice(0, 4), ['arm', '--urgent', '--run', 'r-test'], 'urgent decision card arms');
same(armCalls[0][4], '--attempt', 'urgent arm passes attempt id');
same(armCalls[1].slice(0, 3), ['arm', '--run', 'r-test'], 'owner gate arms');
same(armCalls[1][3], '--attempt', 'owner arm passes attempt id');

// 5. Timed-out phone-notice arm (process killed before it can log) writes an arm-failed row from ask-owner
process.env.PHONE_NOTICE_BIN = cli;
const timeoutRunner = async (bin, args, opts) => {
  if (bin === cli) return { code: null, stdout: '', stderr: '', timedOut: true };
  return runCommand(bin, args, opts);
};
const { askOwner: askOwnerTimeout } = makeAskOwner(T3, { Effect, Schema, runCommand: timeoutRunner }, { workflow: 'test-wf' });
seenSteps = new Set();
await runEffectSync(askOwnerTimeout('decision', { title: 'Timeout arm?', kind: 'decision', notify: false }, { run: 'r-arm-timeout', threadId: '', threadSource: 'none' }));
const wfLog = fs.readFileSync(path.join(process.env.XDG_STATE_HOME, 'agent-ops/workflows.jsonl'), 'utf8');
if (!wfLog.includes('"arm-failed"') || !wfLog.includes('r-arm-timeout')) fail('timed-out arm did not log arm-failed row');

console.log(JSON.stringify({ ok: true }));
});
"""


class PhoneNoticeWorkflowTests(unittest.TestCase):
    def test_workflow_sleep_and_ask_owner_arming(self):
        run_harness("phone-notice-workflow", WORKFLOW_SCENARIO)

    def test_end_to_end_ask_owner_arm_workflow_check_delivers_ntfy(self):
        """Proves opening a question through askOwner arms real phone-notice, runs phone-notice.ts,
        and delivers the real HTTP ntfy push at the scheduled wake time."""
        f = PhoneNoticeFixture()
        self.addCleanup(f.close)
        t_arm = 1_800_000_010_000
        # Card commits 3 seconds after askOwner calls arm
        f.set_items([make_card("r-e2e", "e2e", "Approve end-to-end delivery? Details.", t_arm + 3_000)])

        scenario = f"""
runScenario(async () => {{
  process.env.PHONE_NOTICE_BIN = {json.dumps(str(PHONE_NOTICE_BIN))};
  process.env.PHONE_NOTICE_CONFIG = {json.dumps(str(f.cfg_file))};
  process.env.OPEN_ITEMS_BIN = {json.dumps(str(f.fake_open_items))};
  process.env.PHONE_NOTICE_T3_BIN = {json.dumps(str(f.fake_t3))};
  process.env.XDG_STATE_HOME = {json.dumps(str(f.state_dir))};
  process.env.PHONE_NOTICE_NOW_MS = {json.dumps(str(t_arm))};

  const {{ makeAskOwner }} = globals.__loadHarnessFile('workflow_clients/ask-owner.ts');
  const {{ runCommand }} = globals.__loadHarnessFile('agent_check/intent-check.ts');
  const {{ askOwner }} = makeAskOwner(T3, {{ Effect, Schema, runCommand }}, {{ workflow: 'decision' }});
  seenSteps = new Set();
  await runEffectSync(askOwner('decision', {{ title: 'e2e: Approve end-to-end delivery?', kind: 'decision', notify: false }}, {{ run: 'r-e2e', threadId: '', threadSource: 'none' }}));

  const calls = fs.readFileSync({json.dumps(str(f.t3_log))}, 'utf8').trim().split('\\n').map((l) => JSON.parse(l));
  if (calls.length !== 1) fail('expected 1 t3 workflow start from arm, got ' + calls.length);
  const inputIdx = calls[0].indexOf('--input');
  const payload = JSON.parse(calls[0][inputIdx + 1]);

  // Run the registered phone-notice workflow at the exact wakeAtMs scheduled by arm
  process.env.PHONE_NOTICE_NOW_MS = String(payload.wakeAtMs);
  const res = await runAsync('phone-notice', payload);
  same(res.result.outcome, 'sent', 'workflow delivered push at scheduled wakeAtMs');
  console.log(JSON.stringify({{ ok: true }}));
}});
"""
        run_harness("phone-notice-e2e", scenario)
        self.assertEqual(len(f.ntfy.requests), 1)
        req = f.ntfy.requests[0]
        self.assertEqual(req["path"], "/t3-questions")
        self.assertEqual(req["headers"]["title"], "1 question waits for you in Main")
        self.assertEqual(req["body"], "Approve end-to-end delivery?")
        self.assertEqual(req["headers"]["click"], f.main_url)


class PhoneNoticeRegressionTests(unittest.TestCase):
    """Regression tests for every serious review finding on PR #2619."""

    def setUp(self):
        self.f = PhoneNoticeFixture()
        self.addCleanup(self.f.close)
        self.t0 = 1_800_000_000_000

    # 1-opus-1 / 1-neon-1: card armed mid-minute before T3.ask records askedAt must still deliver
    def test_regression_single_card_armed_before_ask_does_not_drop(self):
        t_arm = self.t0 + 10_000  # mid-minute (97% case)
        r_arm = self.f.run("arm", "--run", "r1", now_ms=t_arm)
        self.assertEqual(r_arm.returncode, 0)
        calls = self.f.t3_calls()
        self.assertEqual(len(calls), 1)
        key1, payload1 = parse_t3_start(calls[0])
        wake1 = payload1["wakeAtMs"]

        # T3.ask commits 3 seconds after arm ran
        self.f.set_items([make_card("r1", "k1", "Approve deploy?", t_arm + 3_000)])
        r_chk = self.f.run("check", "--json", "--run", key1, now_ms=wake1)
        self.assertEqual(r_chk.returncode, 0)
        out1 = json.loads(r_chk.stdout)
        if out1["outcome"] == "sent":
            self.assertEqual(len(self.f.ntfy.requests), 1)
            return
        calls2 = self.f.t3_calls()
        self.assertGreater(len(calls2), 1, "waiting check dropped follow-up wake")
        key2, payload2 = parse_t3_start(calls2[-1])
        self.assertNotEqual(key2, key1, "follow-up wake reused already-running key")
        r_chk2 = self.f.run("check", "--json", "--run", key2, now_ms=payload2["wakeAtMs"])
        self.assertEqual(json.loads(r_chk2.stdout)["outcome"], "sent")
        self.assertEqual(len(self.f.ntfy.requests), 1)

    # 1-astra-1 / 1-neon-1 / 1-opus-1: two cards in same minute, first answered early
    def test_regression_two_cards_same_minute_first_answered_early_does_not_drop_second(self):
        c1_ms = self.t0 + 5_000
        c2_ms = self.t0 + 40_000
        self.assertEqual(self.f.run("arm", "--run", "r1", now_ms=c1_ms).returncode, 0)
        self.assertEqual(self.f.run("arm", "--run", "r2", now_ms=c2_ms).returncode, 0)

        scheduled: dict[str, dict] = {}
        for call in self.f.t3_calls():
            k, p = parse_t3_start(call)
            scheduled.setdefault(k, p)

        # Card 1 answered before 10m; only card 2 remains open
        self.f.set_items([make_card("r2", "k2", "Keep backup?", c2_ms)])
        ran: set[str] = set()
        seen_calls = len(self.f.t3_calls())
        while True:
            pending = sorted(((p["wakeAtMs"], k, p) for k, p in scheduled.items() if k not in ran))
            if not pending:
                break
            wake_ms, key, _ = pending[0]
            ran.add(key)
            self.f.run("check", "--json", "--run", key, now_ms=wake_ms)
            all_calls = self.f.t3_calls()
            for call in all_calls[seen_calls:]:
                k, p = parse_t3_start(call)
                scheduled.setdefault(k, p)
            seen_calls = len(all_calls)
            if self.f.ntfy.requests:
                break

        self.assertEqual(len(self.f.ntfy.requests), 1, "second card lost its reminder")
        self.assertEqual(self.f.ntfy.requests[0]["body"], "Keep backup?")

    # 1-astra-2: urgent arm never blocks on state lock and retries briefly if card has not committed yet
    def test_regression_urgent_arm_does_not_block_on_lock_or_miss_commit(self):
        lock_file = self.f.state_dir / "agent-ops/phone-notice.lock"
        with lock_file.open("a+", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                done = subprocess.run(
                    [sys.executable, str(PHONE_NOTICE_BIN), "arm", "--urgent", "--run", "r-urg"],
                    capture_output=True, text=True, check=False,
                    env=self.f.env(now_ms=self.t0), timeout=3,
                )
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        self.assertEqual(done.returncode, 0)
        key1, p1 = parse_t3_start(self.f.t3_calls()[0])
        self.assertEqual(p1["expectRun"], "r-urg")

        # First wake fires before T3.ask commits r-urg -> schedules short retry instead of dropping
        self.f.set_items([])
        r_early = self.f.run("check", "--json", "--run", key1, "--expect-run", "r-urg", "--expect-attempt", "0", now_ms=p1["wakeAtMs"])
        self.assertEqual(r_early.returncode, 0)
        self.assertEqual(json.loads(r_early.stdout)["outcome"], "waiting")
        key2, p2 = parse_t3_start(self.f.t3_calls()[-1])
        self.assertNotEqual(key2, key1)
        self.assertEqual(p2["expectAttempt"], 1)

        # Card appears before retry fires -> sends immediately
        self.f.set_items([make_card("r-urg", "outage", "Urgent card committed!", p1["wakeAtMs"] + 1000, urgent=True)])
        r_ok = self.f.run("check", "--json", "--run", key2, "--expect-run", "r-urg", "--expect-attempt", "1", now_ms=p2["wakeAtMs"])
        self.assertEqual(json.loads(r_ok.stdout)["outcome"], "sent")
        self.assertEqual(len(self.f.ntfy.requests), 1)

    # 1-astra-3: arm must not block while check runs a slow open-items read
    def test_regression_arm_does_not_block_during_slow_open_items(self):
        started_fifo = self.f.root / "oi-started.fifo"
        release_fifo = self.f.root / "oi-release.fifo"
        os.mkfifo(started_fifo)
        os.mkfifo(release_fifo)
        self.f.fake_open_items.write_text(
            f"#!/bin/sh\necho ready > '{started_fifo}'\ncat '{release_fifo}' > /dev/null\necho '[]'\n",
            encoding="utf-8",
        )
        self.f.fake_open_items.chmod(0o755)

        chk = subprocess.Popen(
            [sys.executable, str(PHONE_NOTICE_BIN), "check", "--json"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env=self.f.env(now_ms=self.t0),
        )
        try:
            with started_fifo.open("r", encoding="utf-8") as sf:
                self.assertEqual(sf.read().strip(), "ready")
            arm = subprocess.run(
                [sys.executable, str(PHONE_NOTICE_BIN), "arm", "--run", "r-slow"],
                capture_output=True, text=True, check=False,
                env=self.f.env(now_ms=self.t0 + 1000), timeout=3,
            )
            self.assertEqual(arm.returncode, 0)
            self.assertEqual(len(self.f.t3_calls()), 1)
        finally:
            with release_fifo.open("w", encoding="utf-8") as rf:
                rf.write("go\n")
            chk.communicate(timeout=5)

    # 1-astra-5: off called while check is reading open-items must prevent ntfy send
    def test_regression_off_during_slow_check_prevents_send(self):
        started_fifo = self.f.root / "off-started.fifo"
        release_fifo = self.f.root / "off-release.fifo"
        os.mkfifo(started_fifo)
        os.mkfifo(release_fifo)
        self.f.set_items([make_card("r1", "k1", "Approve deploy?", self.t0)])
        self.f.fake_open_items.write_text(
            f"#!/bin/sh\necho ready > '{started_fifo}'\ncat '{release_fifo}' > /dev/null\ncat '{self.f.items_file}'\n",
            encoding="utf-8",
        )
        self.f.fake_open_items.chmod(0o755)

        chk = subprocess.Popen(
            [sys.executable, str(PHONE_NOTICE_BIN), "check", "--json"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env=self.f.env(now_ms=self.t0 + 15 * 60_000),
        )
        try:
            with started_fifo.open("r", encoding="utf-8") as sf:
                self.assertEqual(sf.read().strip(), "ready")
            off = subprocess.run(
                [sys.executable, str(PHONE_NOTICE_BIN), "off"],
                capture_output=True, text=True, check=False,
                env=self.f.env(now_ms=self.t0 + 15 * 60_000), timeout=3,
            )
            self.assertEqual(off.returncode, 0)
        finally:
            with release_fifo.open("w", encoding="utf-8") as rf:
                rf.write("go\n")
            chk.communicate(timeout=5)
        self.assertEqual(len(self.f.ntfy.requests), 0, "check sent push after off returned")

    # 1-astra-8: failed follow-up schedule_wake must log schedule-failed, exit non-zero, and count in status
    def test_regression_schedule_failure_logged_and_counted(self):
        self.f.fake_t3.write_text("#!/bin/sh\necho 't3 down' >&2\nexit 1\n", encoding="utf-8")
        self.f.fake_t3.chmod(0o755)
        self.f.set_items([make_card("r1", "k1", "Young card?", self.t0)])

        r_arm = self.f.run("arm", "--run", "r1", now_ms=self.t0)
        self.assertEqual(r_arm.returncode, 1)
        r_chk = self.f.run("check", "--json", now_ms=self.t0 + 5 * 60_000)
        self.assertEqual(r_chk.returncode, 1)
        self.assertEqual(json.loads(r_chk.stdout)["outcome"], "schedule-failed")

        now_real = int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000)
        st = json.loads(self.f.run("status", "--json", now_ms=now_real).stdout)
        self.assertEqual(st["last24h"].get("arm-failed"), 1)
        self.assertEqual(st["last24h"].get("schedule-failed"), 1)

    # 1-astra-9: outage longer than 6 minutes (5+ failed checks) must keep scheduling retries and deliver on recovery
    def test_regression_outage_past_three_retries_still_delivers_on_recovery(self):
        self.f.set_items([make_card("r1", "k1", "Outage test?", self.t0)])
        self.f.ntfy.status = 503
        cur = self.t0 + 12 * 60_000
        for attempt in range(5):
            before = len(self.f.t3_calls())
            r = self.f.run("check", "--json", now_ms=cur)
            self.assertEqual(r.returncode, 1)
            self.assertEqual(json.loads(r.stdout)["outcome"], "send-failed")
            calls = self.f.t3_calls()
            self.assertGreater(len(calls), before, f"stopped scheduling retry on attempt {attempt + 1}")
            _, payload = parse_t3_start(calls[-1])
            self.assertGreater(payload["wakeAtMs"], cur)
            cur = payload["wakeAtMs"]

        self.f.ntfy.requests.clear()
        self.f.ntfy.status = 200
        r_ok = self.f.run("check", "--json", now_ms=cur)
        self.assertEqual(r_ok.returncode, 0)
        self.assertEqual(json.loads(r_ok.stdout)["outcome"], "sent")
        self.assertEqual(len(self.f.ntfy.requests), 1)

    # 2-opus-2 / 2-astra-1: urgent commit retry must still be scheduled even when another card is sent
    def test_regression_urgent_commit_retry_not_skipped_when_other_card_sends(self):
        ordinary = make_card("r-ord", "ord", "Ordinary due card?", self.t0 - 15 * 60_000)
        self.f.set_items([ordinary])
        r = self.f.run("check", "--json", "--run", "urgent-r-urg", "--expect-run", "r-urg", "--expect-attempt", "0", now_ms=self.t0)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(json.loads(r.stdout)["outcome"], "sent")
        self.assertEqual(len(self.f.ntfy.requests), 1)
        # MUST still schedule the urgent commit retry for r-urg (filter start calls, ignoring workflow show)
        starts = [c for c in self.f.t3_calls() if "--key" in c]
        self.assertTrue(
            any(parse_t3_start(c)[1].get("expectRun") == "r-urg" for c in starts),
            f"urgent commit retry was skipped when ordinary card sent: {starts}",
        )

    # 2-astra-2: a card read at 9:55 must not be treated as 10:05 old if open-items finishes slowly
    def test_regression_slow_open_items_snapshot_uses_read_start_time_for_age(self):
        # Simulate open-items starting at 9:55 (card age 595s < 600s) and finishing at 10:05 (605s)
        t_asked = self.t0
        clock_file = self.f.root / "clock-ms"
        clock_file.write_text(str(t_asked + 595_000), encoding="utf-8")
        # Wrapper advances fake clock? Instead, inject a tiny python open-items that sleeps 0ms
        # while testing evaluate directly via check: use real wall clock? No: check reads open-items
        # after recording read_started_ms, so we can test with a 1-second delay? No sleeps!
        # Use a python harness importing executable_phone-notice and monkeypatching now_ms to return
        # 595s before read_open_items and 605s after read_open_items (zero sleep, deterministic!).
        pn = load_module(PHONE_NOTICE_BIN, "phone_notice_snapshot_age_test")
        card = make_card("r-edge", "edge", "Answered at 9:59?", t_asked)
        clock_box = [t_asked + 595_000]
        orig_now = pn.now_ms
        orig_read = pn.read_open_items
        orig_sched = pn.schedule_wake
        orig_send = pn.send_ntfy
        sent_calls = []
        env_backup = {k: os.environ.get(k) for k in ("PHONE_NOTICE_CONFIG", "XDG_STATE_HOME", "PHONE_NOTICE_NOW_MS")}
        def slow_read():
            # Snapshot taken at 9:55; read finishes 10 seconds later at 10:05
            clock_box[0] = t_asked + 605_000
            return ([card], "", 0)
        try:
            os.environ["PHONE_NOTICE_CONFIG"] = str(self.f.cfg_file)
            os.environ["XDG_STATE_HOME"] = str(self.f.state_dir)
            os.environ.pop("PHONE_NOTICE_NOW_MS", None)
            pn.now_ms = lambda: clock_box[0]
            pn.read_open_items = slow_read
            pn.schedule_wake = lambda wake_at_ms, **kw: (True, f"wake-{wake_at_ms // 1000}", "started", wake_at_ms)
            pn.send_ntfy = lambda cfg, title, body, urgent: (sent_calls.append((title, body)) or (True, "http 200"))
            rc = pn.cmd_check(as_json=False, run_tag="wake-early")
        finally:
            pn.now_ms = orig_now
            pn.read_open_items = orig_read
            pn.schedule_wake = orig_sched
            pn.send_ntfy = orig_send
            for k, v in env_backup.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.assertEqual(rc, 0)
        self.assertEqual(sent_calls, [], "check used post-read clock and falsely sent a 9:55 snapshot")

    # 2-astra-3 / 3-astra-5: real phone-notice check failing to start follow-up timer triggers in-workflow durable sleep retry
    def test_regression_workflow_retries_in_place_when_schedule_fails(self):
        # Wire the REAL phone-notice binary into phone-notice.ts: fake t3 fails on attempt 1 (young card -> schedule-failed),
        # then succeeds after the workflow's durable retry sleep when the card has crossed 10m.
        t_asked = self.t0
        self.f.set_items([make_card("r-real-retry", "rr", "Retry through real CLI?", t_asked)])
        t3_count = self.f.root / "t3-count"
        t3_count.write_text("0", encoding="utf-8")
        self.f.fake_t3.write_text(
            f"#!{sys.executable}\n"
            f"import json, sys\n"
            f"p = {str(t3_count)!r}\n"
            f"n = int(open(p).read()) + 1\n"
            f"open(p, 'w').write(str(n))\n"
            f"if n == 1:\n"
            f"    sys.stderr.write('No running T3 Code server\\n')\n"
            f"    sys.exit(1)\n"
            f"print(json.dumps({{'run': {{'id': 'pn-retry-ok', 'status': 'waiting'}}}}))\n",
            encoding="utf-8",
        )
        self.f.fake_t3.chmod(0o755)
        now_file = self.f.root / "now-ms"
        now_file.write_text(str(t_asked + 5 * 60_000), encoding="utf-8")
        # Thin wrapper only advances fake PHONE_NOTICE_NOW_MS between attempt 1 (5m -> schedule-failed) and attempt 2 (12m -> sent)
        wrapper = self.f.bin_dir / "phone-notice-wrap"
        wrapper.write_text(
            f"#!{sys.executable}\n"
            f"import os, subprocess, sys\n"
            f"n = int(open({str(t3_count)!r}).read())\n"
            f"env = dict(os.environ)\n"
            f"env['PHONE_NOTICE_NOW_MS'] = str({t_asked + 5 * 60_000} if n == 0 else {t_asked + 12 * 60_000})\n"
            f"r = subprocess.run([sys.executable, {str(PHONE_NOTICE_BIN)!r}, *sys.argv[1:]], env=env)\n"
            f"sys.exit(r.returncode)\n",
            encoding="utf-8",
        )
        wrapper.chmod(0o755)

        scenario = f"""
runScenario(async () => {{
  process.env.PHONE_NOTICE_BIN = {json.dumps(str(wrapper))};
  process.env.PHONE_NOTICE_CONFIG = {json.dumps(str(self.f.cfg_file))};
  process.env.OPEN_ITEMS_BIN = {json.dumps(str(self.f.fake_open_items))};
  process.env.PHONE_NOTICE_T3_BIN = {json.dumps(str(self.f.fake_t3))};
  process.env.XDG_STATE_HOME = {json.dumps(str(self.f.state_dir))};
  sleeps.length = 0;
  const res = await runAsync('phone-notice', {{ wakeAtMs: Date.now() - 1000, wakeKey: 'wake-real-1' }});
  same(res.result.outcome, 'sent', 'real phone-notice check triggered in-workflow retry and delivered');
  if (sleeps.length !== 1) fail('expected 1 in-workflow retry sleep, got ' + sleeps.length);
  same(sleeps[0].duration, '120 seconds', 'retry sleep used backoff duration from real check');
  console.log(JSON.stringify({{ ok: true }}));
}});
"""
        run_harness("phone-notice-sched-fail-retry", scenario)
        self.assertEqual(len(self.f.ntfy.requests), 1)
        self.assertEqual(self.f.ntfy.requests[0]["body"], "Retry through real CLI?")

    # 2-astra-4: failed phone-notice arm via askOwner must log exactly ONE arm-failed row, not two
    def test_regression_ask_owner_arm_failure_counted_once(self):
        self.f.fake_t3.write_text("#!/bin/sh\necho 't3 down' >&2\nexit 1\n", encoding="utf-8")
        self.f.fake_t3.chmod(0o755)
        scenario = f"""
runScenario(async () => {{
  process.env.PHONE_NOTICE_BIN = {json.dumps(str(PHONE_NOTICE_BIN))};
  process.env.PHONE_NOTICE_CONFIG = {json.dumps(str(self.f.cfg_file))};
  process.env.PHONE_NOTICE_T3_BIN = {json.dumps(str(self.f.fake_t3))};
  process.env.XDG_STATE_HOME = {json.dumps(str(self.f.state_dir))};
  const {{ makeAskOwner }} = globals.__loadHarnessFile('workflow_clients/ask-owner.ts');
  const {{ runCommand }} = globals.__loadHarnessFile('agent_check/intent-check.ts');
  const {{ askOwner }} = makeAskOwner(T3, {{ Effect, Schema, runCommand }}, {{ workflow: 'decision' }});
  seenSteps = new Set();
  await runEffectSync(askOwner('decision', {{ title: 'Single count?', kind: 'decision', notify: false }}, {{ run: 'r-once', threadId: '', threadSource: 'none' }}));
  console.log(JSON.stringify({{ ok: true }}));
}});
"""
        run_harness("phone-notice-arm-fail-once", scenario)
        arm_failed = [r for r in self.f.log_rows() if r.get("outcome") == "arm-failed"]
        self.assertEqual(len(arm_failed), 1, f"expected 1 arm-failed row, got {len(arm_failed)}: {arm_failed}")

    # 3-opus-1: failed arm or switch-on leaves pending recovery marker picked up by watchdog and `on` exits non-zero
    def test_regression_failed_arm_and_switch_on_recover_without_losing_question(self):
        self.f.fake_t3.write_text("#!/bin/sh\necho 't3 down' >&2\nexit 1\n", encoding="utf-8")
        self.f.fake_t3.chmod(0o755)
        self.f.set_items([make_card("r1", "k1", "Opened during T3 restart?", self.t0)])

        self.assertEqual(self.f.run("arm", "--run", "r1", now_ms=self.t0).returncode, 1)
        pending_dir = self.f.state_dir / "agent-ops/phone-notice-pending"
        self.assertTrue(any(pending_dir.iterdir()), "failed arm must leave pending marker for watchdog recovery")

        # Switching on while T3 is down must also exit non-zero and leave pending marker
        self.f.run("off", now_ms=self.t0 + 1000)
        r_on = self.f.run("on", now_ms=self.t0 + 2000)
        self.assertEqual(r_on.returncode, 1, "on must fail when catch-up timer cannot start")
        self.assertTrue(any(pending_dir.iterdir()), "failed on must leave pending marker")

        # Recovery check (invoked by watchdog on next scan) delivers the waiting card and clears pending marker
        r_rec = self.f.run("check", "--json", "--run", "watchdog-recover", now_ms=self.t0 + 15 * 60_000)
        self.assertEqual(r_rec.returncode, 0)
        self.assertEqual(json.loads(r_rec.stdout)["outcome"], "sent")
        self.assertFalse(any(pending_dir.iterdir()), "clean recovery check must clear pending marker")
        self.assertEqual(len(self.f.ntfy.requests), 1)

    # 3-astra-1: a sibling question crossing 10m during a slow read is rechecked and batched into the send
    def test_regression_sibling_crossing_ten_minutes_during_slow_read_is_batched(self):
        pn = load_module(PHONE_NOTICE_BIN, "phone_notice_sibling_batch_test")
        t_first = self.t0
        t_second = self.t0 + 15_000
        c1 = make_card("r1", "k1", "First question?", t_first)
        c2 = make_card("r2", "k2", "Second question?", t_second)
        # First read starts at 10:10 / 9:55 and finishes 12s later at 10:22 / 10:07; re-read confirms both still open
        clock_box = [t_first + 610_000]
        read_calls = [0]
        sent_batches = []
        orig_now, orig_read, orig_sched, orig_send = pn.now_ms, pn.read_open_items, pn.schedule_wake, pn.send_ntfy
        env_backup = {k: os.environ.get(k) for k in ("PHONE_NOTICE_CONFIG", "XDG_STATE_HOME", "PHONE_NOTICE_NOW_MS")}

        def slow_read():
            read_calls[0] += 1
            if read_calls[0] == 1:
                clock_box[0] = t_first + 622_000
            else:
                clock_box[0] = t_first + 623_000
            return ([c1, c2], "", 0)

        try:
            os.environ["PHONE_NOTICE_CONFIG"] = str(self.f.cfg_file)
            os.environ["XDG_STATE_HOME"] = str(self.f.state_dir)
            os.environ.pop("PHONE_NOTICE_NOW_MS", None)
            pn.now_ms = lambda: clock_box[0]
            pn.read_open_items = slow_read
            pn.schedule_wake = lambda wake_at_ms, **kw: (True, f"wake-{wake_at_ms // 1000}", "started", wake_at_ms)
            pn.send_ntfy = lambda cfg, title, body, urgent: (sent_batches.append((title, body)) or (True, "http 200"))
            rc = pn.cmd_check(as_json=False, run_tag="wake-1")
        finally:
            pn.now_ms, pn.read_open_items, pn.schedule_wake, pn.send_ntfy = orig_now, orig_read, orig_sched, orig_send
            for k, v in env_backup.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        self.assertEqual(rc, 0)
        self.assertEqual(read_calls[0], 2, "expected one fresh re-read when sibling crossed 10m during slow read")
        self.assertEqual(sent_batches, [("2 questions wait for you in Main", "First question?")])

    # 3-astra-2: folded urgent card propagates urgency in open-items, and active urgent run retries past 5 attempts
    def test_regression_urgent_folded_card_and_paused_urgent_run_not_dropped(self):
        # Part A: open-items propagates urgent=True from folded card onto parent gate
        oi = load_module(OPEN_ITEMS_BIN, "open_items_fold_urgent_test")
        table = oi.load_gate_movers(str(GATE_MOVERS_PATH))
        gate_q = {
            "runId": "run-g", "name": "approve-plan", "askedAt": "2026-12-24T00:00:00Z",
            "request": {"title": "Approve plan?", "links": [{"label": "PR", "url": "https://example.test/pr/1"}], "data": {}},
        }
        urg_card_q = {
            "runId": "run-u", "name": "decision", "kind": "decision", "askedAt": "2026-12-24T00:01:00Z",
            "request": {"title": "u: Urgent decision?", "kind": "decision", "links": [{"label": "PR", "url": "https://example.test/pr/1"}], "data": {"urgent": True, "recommendation": "Yes."}},
        }
        entries = [oi.entry(gate_q, table), oi.entry(urg_card_q, table)]
        folded = oi.fold(entries, set(), None)
        attached = oi.attach_folds(entries, folded)
        self.assertEqual(len(attached), 1)
        self.assertEqual(attached[0]["urgent_folded_runs"], ["run-u"], "urgent folded card runId must be recorded on gate")

        # Part B: an active urgent run still running at attempt 6 keeps retrying until it opens or ends
        self.f.fake_t3.write_text(
            f"#!{sys.executable}\n"
            f"import json, sys\n"
            f"with open({str(self.f.t3_log)!r}, 'a', encoding='utf-8') as f:\n"
            f"    f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
            f"if len(sys.argv) >= 3 and sys.argv[2] == 'show':\n"
            f"    print(json.dumps({{'run': {{'id': 'r-slow-urg', 'status': 'running'}}}}))\n"
            f"else:\n"
            f"    print(json.dumps({{'run': {{'id': 'pn-run-1', 'status': 'waiting'}}}}))\n",
            encoding="utf-8",
        )
        self.f.fake_t3.chmod(0o755)
        self.f.set_items([])
        r6 = self.f.run("check", "--json", "--run", "urgent-r-slow-urg-r6", "--expect-run", "r-slow-urg", "--expect-attempt", "6", now_ms=self.t0)
        self.assertEqual(r6.returncode, 0)
        self.assertEqual(json.loads(r6.stdout)["outcome"], "waiting", "active urgent run must keep retrying past 5 attempts")

        # Part C: once T3 reports the urgent run completed, retrying stops cleanly
        self.f.fake_t3.write_text(
            f"#!{sys.executable}\n"
            f"import json, sys\n"
            f"if len(sys.argv) >= 3 and sys.argv[2] == 'show':\n"
            f"    print(json.dumps({{'run': {{'id': 'r-slow-urg', 'status': 'completed'}}}}))\n"
            f"else:\n"
            f"    print(json.dumps({{'run': {{'id': 'pn-run-1', 'status': 'waiting'}}}}))\n",
            encoding="utf-8",
        )
        self.f.fake_t3.chmod(0o755)
        r_done = self.f.run("check", "--json", "--run", "urgent-r-slow-urg-r7", "--expect-run", "r-slow-urg", "--expect-attempt", "7", now_ms=self.t0 + 60_000)
        self.assertEqual(r_done.returncode, 0)
        self.assertEqual(json.loads(r_done.stdout)["outcome"], "none", "completed urgent run must stop retrying")

    # 3-astra-3: if arm writes arm-failed AND caller also writes arm-failed for same attempt on timeout race, status counts 1
    def test_regression_duplicate_attempt_arm_failed_counted_once_in_status(self):
        log_path = self.f.state_dir / "agent-ops/workflows.jsonl"
        now_real = int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000)
        utc_now = iso_at(now_real)
        log_path.write_text(
            json.dumps({"utc": utc_now, "workflow": "phone-notice", "run": "r-dup", "stage": "phone-notice", "outcome": "arm-failed", "attempt": "r-dup:decision:1"}) + "\n"
            + json.dumps({"utc": utc_now, "workflow": "decision", "run": "r-dup", "stage": "phone-notice", "outcome": "arm-failed", "attempt": "r-dup:decision:1"}) + "\n",
            encoding="utf-8",
        )
        st = json.loads(self.f.run("status", "--json", now_ms=now_real).stdout)
        self.assertEqual(st["last24h"]["arm-failed"], 1, "same attempt logged twice on timeout race must count once")

    # 4-astra-1 / 4-opus-1: an older check whose read started before a new failed arm must NOT erase the pending marker
    def test_regression_older_check_does_not_erase_newer_pending_marker(self):
        started_fifo = self.f.root / "pend-started.fifo"
        release_fifo = self.f.root / "pend-release.fifo"
        os.mkfifo(started_fifo)
        os.mkfifo(release_fifo)
        self.f.fake_open_items.write_text(
            f"#!/bin/sh\necho ready > '{started_fifo}'\ncat '{release_fifo}' > /dev/null\necho '[]'\n",
            encoding="utf-8",
        )
        self.f.fake_open_items.chmod(0o755)
        self.f.fake_t3.write_text("#!/bin/sh\necho 't3 down' >&2\nexit 1\n", encoding="utf-8")
        self.f.fake_t3.chmod(0o755)

        chk = subprocess.Popen(
            [sys.executable, str(PHONE_NOTICE_BIN), "check", "--json"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env=self.f.env(now_ms=self.t0),
        )
        try:
            with started_fifo.open("r", encoding="utf-8") as sf:
                self.assertEqual(sf.read().strip(), "ready")
            # A newer question fails to arm at t0 + 5000 while older check (read started at t0) is still running
            r_arm = self.f.run("arm", "--run", "r-new-fail", now_ms=self.t0 + 5_000)
            self.assertEqual(r_arm.returncode, 1)
        finally:
            with release_fifo.open("w", encoding="utf-8") as rf:
                rf.write("go\n")
            chk.communicate(timeout=5)

        pending_dir = self.f.state_dir / "agent-ops/phone-notice-pending"
        self.assertTrue(any(pending_dir.iterdir()), "older check erased a pending marker written after its read started")

    # 4-astra-2 / 4-opus-2: 3 questions across 2 consecutive slow reads all get batched, and failed re-read does not send stale batch
    def test_regression_multi_slow_reads_batch_all_three_and_failed_reread_aborts_stale_send(self):
        pn = load_module(PHONE_NOTICE_BIN, "phone_notice_multi_reread_test")
        c1 = make_card("r1", "k1", "First?", self.t0)
        c2 = make_card("r2", "k2", "Second?", self.t0 + 16_000)
        c3 = make_card("r3", "k3", "Third?", self.t0 + 46_000)
        # Read 1: 10:10 -> 10:28 (c2 crossed); Read 2: 10:28 -> 10:51 (c3 crossed); Read 3: 10:51 -> 10:52 (all 3 due!)
        clock_box = [self.t0 + 610_000]
        read_calls = [0]
        sent_batches = []
        orig_now, orig_read, orig_sched, orig_send = pn.now_ms, pn.read_open_items, pn.schedule_wake, pn.send_ntfy
        env_backup = {k: os.environ.get(k) for k in ("PHONE_NOTICE_CONFIG", "XDG_STATE_HOME", "PHONE_NOTICE_NOW_MS")}

        def slow_reads():
            read_calls[0] += 1
            if read_calls[0] == 1:
                clock_box[0] = self.t0 + 628_000
            elif read_calls[0] == 2:
                clock_box[0] = self.t0 + 651_000
            else:
                clock_box[0] = self.t0 + 652_000
            return ([c1, c2, c3], "", 0)

        try:
            os.environ["PHONE_NOTICE_CONFIG"] = str(self.f.cfg_file)
            os.environ["XDG_STATE_HOME"] = str(self.f.state_dir)
            os.environ.pop("PHONE_NOTICE_NOW_MS", None)
            pn.now_ms = lambda: clock_box[0]
            pn.read_open_items = slow_reads
            pn.schedule_wake = lambda wake_at_ms, **kw: (True, f"wake-{wake_at_ms // 1000}", "started", wake_at_ms)
            pn.send_ntfy = lambda cfg, title, body, urgent: (sent_batches.append((title, body)) or (True, "http 200"))
            rc = pn.cmd_check(as_json=False, run_tag="wake-3")
        finally:
            pn.now_ms, pn.read_open_items, pn.schedule_wake, pn.send_ntfy = orig_now, orig_read, orig_sched, orig_send
            for k, v in env_backup.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        self.assertEqual(rc, 0)
        self.assertEqual(read_calls[0], 3, "must re-read whenever another question crosses 10m during a slow read")
        self.assertEqual(sent_batches, [("3 questions wait for you in Main", "First?")])

        # Part B: if the re-read fails, check MUST fail and retry instead of sending the stale 10:10 partial batch
        f2 = PhoneNoticeFixture()
        self.addCleanup(f2.close)
        clock_box2 = [self.t0 + 610_000]
        read_calls2 = [0]
        sent_batches2 = []

        def slow_then_fail():
            read_calls2[0] += 1
            if read_calls2[0] == 1:
                clock_box2[0] = self.t0 + 628_000
                return ([c1, c2], "", 0)
            return (None, "open-items failed on re-read", 1)

        try:
            os.environ["PHONE_NOTICE_CONFIG"] = str(f2.cfg_file)
            os.environ["XDG_STATE_HOME"] = str(f2.state_dir)
            os.environ.pop("PHONE_NOTICE_NOW_MS", None)
            pn.now_ms = lambda: clock_box2[0]
            pn.read_open_items = slow_then_fail
            pn.schedule_wake = lambda wake_at_ms, **kw: (True, f"retry-{wake_at_ms // 1000}", "started", wake_at_ms)
            pn.send_ntfy = lambda cfg, title, body, urgent: (sent_batches2.append((title, body)) or (True, "http 200"))
            rc2 = pn.cmd_check(as_json=False, run_tag="wake-fail-reread")
        finally:
            pn.now_ms, pn.read_open_items, pn.schedule_wake, pn.send_ntfy = orig_now, orig_read, orig_sched, orig_send
            for k, v in env_backup.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        self.assertEqual(rc2, 1, "failed re-read must return check-failed (1)")
        self.assertEqual(sent_batches2, [], "failed re-read must not send stale partial batch")

    # 4-astra-3: check-failed retry must preserve expectRun so a paused urgent workflow is still tracked
    def test_regression_check_failed_retry_preserves_expect_run(self):
        self.f.set_items([], exit_code=1)  # open-items fails during T3 interruption
        r = self.f.run("check", "--json", "--run", "urgent-r-u9", "--expect-run", "r-u9", "--expect-attempt", "0", now_ms=self.t0)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(json.loads(r.stdout)["outcome"], "check-failed")
        starts = [c for c in self.f.t3_calls() if "--key" in c]
        self.assertEqual(len(starts), 1)
        _, payload = parse_t3_start(starts[0])
        self.assertEqual(payload.get("expectRun"), "r-u9", "check-failed retry dropped expectRun")

    # 4-astra-4 / 4-opus-3: urgent decision notified while folded under a gate must not ring again when shown alone,
    # and an already-notified urgent decision folded under a new ordinary gate must not make that gate urgent.
    def test_regression_folded_urgent_decision_shares_identity_with_standalone_card(self):
        oi = load_module(OPEN_ITEMS_BIN, "open_items_fold_identity_test")
        table = oi.load_gate_movers(str(GATE_MOVERS_PATH))
        gate_q = {
            "runId": "run-g1", "name": "approve-plan", "askedAt": iso_at(self.t0),
            "request": {"title": "Approve plan?", "links": [{"label": "PR", "url": "https://example.test/pr/9"}], "data": {}},
        }
        urg_q = {
            "runId": "run-u1", "name": "decision", "kind": "decision", "askedAt": iso_at(self.t0 + 1000),
            "request": {"title": "u: Urgent fix?", "kind": "decision", "links": [{"label": "PR", "url": "https://example.test/pr/9"}], "data": {"urgent": True, "recommendation": "Yes."}},
        }
        entries = [oi.entry(gate_q, table), oi.entry(urg_q, table)]
        attached = oi.attach_folds(entries, oi.fold(entries, set(), None))
        self.f.set_items(attached)
        r1 = self.f.run("check", "--json", now_ms=self.t0 + 5_000)
        self.assertEqual(json.loads(r1.stdout)["outcome"], "sent")
        self.assertEqual(len(self.f.ntfy.requests), 1)

        # Gate is answered, urgent decision remains open alone -> must NOT ring a second time!
        self.f.set_items([oi.entry(urg_q, table)])
        r2 = self.f.run("check", "--json", now_ms=self.t0 + 60_000)
        self.assertEqual(json.loads(r2.stdout)["outcome"], "none", "urgent card rang twice after gate closed")
        self.assertEqual(len(self.f.ntfy.requests), 1)

        # New ordinary gate opens and folds the ALREADY-NOTIFIED urgent decision -> must NOT bypass quiet window!
        gate2_q = {
            "runId": "run-g2", "name": "approve-plan", "askedAt": iso_at(self.t0 + 120_000),
            "request": {"title": "Second ordinary gate?", "links": [{"label": "PR", "url": "https://example.test/pr/9"}], "data": {}},
        }
        entries2 = [oi.entry(gate2_q, table), oi.entry(urg_q, table)]
        attached2 = oi.attach_folds(entries2, oi.fold(entries2, set(), None))
        self.f.set_items(attached2)
        r3 = self.f.run("check", "--json", now_ms=self.t0 + 130_000)
        self.assertEqual(json.loads(r3.stdout)["outcome"], "waiting", "already-notified folded urgent card broke quiet for new ordinary gate")
        self.assertEqual(len(self.f.ntfy.requests), 1)

    # 5-astra-1: an empty/unreadable pending file must never be treated as ts=0 and erased by cleanup
    def test_regression_unreadable_pending_file_is_not_erased_by_check(self):
        pending_dir = self.f.state_dir / "agent-ops/phone-notice-pending"
        pending_dir.mkdir(parents=True, exist_ok=True)
        partial = pending_dir / "in-flight.json"
        partial.write_text("", encoding="utf-8")
        self.f.set_items([])
        r = self.f.run("check", "--json", now_ms=self.t0 + 10_000)
        self.assertEqual(r.returncode, 0)
        self.assertTrue(partial.exists(), "cleanup erased an empty/unreadable pending file")

    # 5-astra-2 / 5-opus-1: a sibling crossing 10m during a lock wait or status lookup after read triggers fresh re-read before send
    def test_regression_lock_wait_crossing_ten_minutes_triggers_fresh_reread_before_send(self):
        pn = load_module(PHONE_NOTICE_BIN, "phone_notice_lock_wait_reread_test")
        c1 = make_card("r1", "k1", "First?", self.t0)
        c2 = make_card("r2", "k2", "Second?", self.t0 + 16_000)
        # First read runs fast (10:10 -> 10:12, c2 still at 9:56), then lock acquisition takes 5s (to 10:17, c2 now 10:01)
        clock_box = [self.t0 + 610_000]
        read_calls = [0]
        lock_calls = [0]
        sent_batches = []
        orig_now, orig_read, orig_lock, orig_sched, orig_send = (
            pn.now_ms, pn.read_open_items, pn.state_lock, pn.schedule_wake, pn.send_ntfy,
        )
        env_backup = {k: os.environ.get(k) for k in ("PHONE_NOTICE_CONFIG", "XDG_STATE_HOME", "PHONE_NOTICE_NOW_MS")}

        def fast_read():
            read_calls[0] += 1
            clock_box[0] += 2_000
            return ([c1, c2], "", 0)

        import contextlib

        @contextlib.contextmanager
        def delayed_lock():
            lock_calls[0] += 1
            if lock_calls[0] == 1:
                clock_box[0] = self.t0 + 617_000  # c2 crosses 10m while waiting for lock
            yield

        try:
            os.environ["PHONE_NOTICE_CONFIG"] = str(self.f.cfg_file)
            os.environ["XDG_STATE_HOME"] = str(self.f.state_dir)
            os.environ.pop("PHONE_NOTICE_NOW_MS", None)
            pn.now_ms = lambda: clock_box[0]
            pn.read_open_items = fast_read
            pn.state_lock = delayed_lock
            pn.schedule_wake = lambda wake_at_ms, **kw: (True, f"wake-{wake_at_ms // 1000}", "started", wake_at_ms)
            pn.send_ntfy = lambda cfg, title, body, urgent: (sent_batches.append((title, body)) or (True, "http 200"))
            rc = pn.cmd_check(as_json=False, run_tag="wake-lock")
        finally:
            pn.now_ms, pn.read_open_items, pn.state_lock, pn.schedule_wake, pn.send_ntfy = (
                orig_now, orig_read, orig_lock, orig_sched, orig_send,
            )
            for k, v in env_backup.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        self.assertEqual(rc, 0)
        self.assertEqual(read_calls[0], 2, "must re-read when sibling crossed 10m during lock wait before send")
        self.assertEqual(sent_batches, [("2 questions wait for you in Main", "First?")])


def tearDownModule():
    node_worker.close()


if __name__ == "__main__":
    unittest.main()
