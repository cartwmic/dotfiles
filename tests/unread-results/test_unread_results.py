#!/usr/bin/env python3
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
import threading
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
import t3_store  # noqa: E402

PY_SCRIPT = REPO / "dot_local/share/agent-harness/workflow_clients/unread_results.py"
NOW = "2026-12-26T08:02:00Z"
MSG_TABLE = "orchestration_v2_projection_messages"


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


UR = load_module("unread_results_mod", PY_SCRIPT)


def add_msg(t3_home: Path, mid: str, tid: str, role: str, created_at: str, text: str, created_by: str | None = None) -> None:
    payload: dict[str, object] = {"text": text}
    if created_by is not None:
        payload["createdBy"] = created_by
    t3_store.add(
        t3_home,
        MSG_TABLE,
        message_id=mid,
        thread_id=tid,
        role=role,
        created_at=created_at,
        payload_json=json.dumps(payload),
    )


class PureDomainTests(unittest.TestCase):
    def test_scrub_removes_secrets_private_terms_and_voice_sign_in(self):
        raw = (
            "token ghp_1234567890abcdefghij1234 key sk-abc1234567890abcdef "
            "ref " + "op:" + "//vault/item/pass bearer abcdef12345678901234 "
            "host acme-work-computer employer AcmeCorp "
            "id message:mcp:client%3A11111111-2222-3333-4444-555555555555:msg-1"
        )
        cleaned = UR.scrub_text(
            raw,
            "message:mcp:client%3A11111111-2222-3333-4444-555555555555:",
            ["acme-work-computer", "AcmeCorp"],
        )
        for secret in ("ghp_", "sk-abc", "op:" + "//", "abcdef123456", "acme", "AcmeCorp", "11111111-2222"):
            self.assertNotIn(secret, cleaned)
        self.assertIn("[REDACTED_PRIVATE]", cleaned)
        self.assertIn("owner-voice:msg-1", cleaned)

    def test_render_splits_new_older_docs_folded_answers_and_backlog_line(self):
        store = UR.empty_store()
        store["backlog"] = {
            "label": "19 December backlog",
            "url": "https://shartifacts.example.invalid/view/bk1",
            "cutoff": "2026-12-25T00:00:00Z",
        }
        store["items"] = [
            {
                "id": "m-0001", "subject": "Reading reviews", "kind": "doc", "title": "AlphaSignal review",
                "request": "Is AlphaSignal worth it?", "result": "Not worth it; 0 of 10 saved posts.",
                "links": ["https://shartifacts.example.invalid/view/a1"],
                "asked_at": "2026-12-25T08:00:00Z", "updated_at": "2026-12-25T08:12:00Z",
                "in_backlog": False, "status": "unread",
            },
            {
                "id": "m-0002", "subject": "Homelab", "kind": "answer", "title": "Dell test speed",
                "request": "Why is Dell slower?", "result": "Dell took 286s vs 126s.",
                "links": [], "asked_at": "2026-12-25T07:00:00Z", "updated_at": "2026-12-25T07:10:00Z",
                "in_backlog": False, "status": "unread",
            },
            {
                "id": "m-0003", "subject": "Allowances", "kind": "answer", "title": "Codex pace",
                "request": "Will Codex last?", "result": "28% left by Saturday 4 pm.",
                "links": [], "asked_at": "2026-12-26T07:37:00Z", "updated_at": "2026-12-26T07:38:00Z",
                "in_backlog": False, "status": "unread",
            },
            {
                "id": "m-0004", "subject": "Board & backlog", "kind": "doc", "title": "Blood script list",
                "request": "List scripts", "result": "82 Python copies can go.",
                "links": ["https://shartifacts.example.invalid/view/b1"],
                "asked_at": "2026-12-24T05:00:00Z", "updated_at": "2026-12-24T05:10:00Z",
                "in_backlog": True, "status": "unread",
            },
        ]
        lines, shown = UR.render_catchup(store, "2026-12-26T06:29:00Z", "main")
        text = "\n".join(lines)
        self.assertIn("## New answers and results", text)
        self.assertIn("1. Codex pace — Will Codex last?", text)
        self.assertIn("## Older unread reports, pages and files", text)
        self.assertIn("2. AlphaSignal review — Not worth it; 0 of 10 saved posts. https://shartifacts.example.invalid/view/a1", text)
        self.assertIn('- Homelab, 1 unread, oldest 25 December; say "show Homelab"', text)
        self.assertIn('- 19 December backlog: 1 unread (1 pages/files/trials, 0 answers & results) — https://shartifacts.example.invalid/view/bk1; say "seen <subject>" or "seen backlog"', text)
        self.assertEqual(shown, ["m-0003", "m-0001"])

    def test_bounded_state_rescrubs_stored_items_and_matches_spaced_seen_ack(self):
        items = [
            {
                "id": "m-0001", "subject": "Reading reviews", "kind": "doc", "title": "AlphaSignal versus X",
                "request": "Review AlphaSignal on SecretHost", "result": "Not worth it for SecretHost.",
                "links": ["https://shartifacts.example.invalid/view/as1"],
                "updated_at": "2026-12-20T01:00:00Z", "status": "unread",
            },
            {
                "id": "m-0002", "subject": "Dogfooding", "kind": "doc", "title": "Shorter instructions and FreeHand",
                "request": "Test FreeHand", "result": "18% pricier.", "links": [],
                "updated_at": "2026-12-20T02:00:00Z", "status": "unread",
            },
            {
                "id": "m-0099", "subject": "Reports", "kind": "doc", "title": "Old seen report",
                "request": "Audit SecretHost", "result": "Done.",
                "links": ["https://shartifacts.example.invalid/view/old1"],
                "updated_at": "2026-12-21T02:00:00Z", "status": "seen",
            },
        ]
        for i in range(3, 40):
            items.append({
                "id": f"m-{i:04d}", "subject": "General", "kind": "answer", "title": f"Unrelated item {i}",
                "request": f"Question {i}", "result": f"Answer {i}", "links": [],
                "updated_at": f"2026-12-25T{i % 24:02d}:00:00Z", "status": "unread",
            })
        chunk = [{"speaker": "OWNER", "text": "i've seen shorter instructions in free hand and alpha signal"}]
        state_text = UR.build_bounded_state(items, chunk, extra_terms=["SecretHost"])
        self.assertIn("[m-0001]", state_text)
        self.assertIn("[m-0002]", state_text)
        self.assertIn("https://shartifacts.example.invalid/view/old1", state_text)
        self.assertNotIn("SecretHost", state_text)
        self.assertIn("[REDACTED_PRIVATE]", state_text)

    def test_apply_ops_reopens_doc_link_prepends_new_link_guards_stale_and_keeps_distinct_pr_questions(self):
        store = UR.empty_store()
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "none.sqlite"
            si = Path(td) / "si"
            UR.apply_ops(store, {
                "adds": [
                    {
                        "subject": "Homelab", "kind": "doc", "title": "Plan",
                        "request": "Share plan", "result": "Detailed long first version of the plan.",
                        "links": ["https://shartifacts.example.invalid/view/p1"],
                        "asked_at": "2026-12-25T08:00:00Z", "updated_at": "2026-12-25T08:05:00Z",
                    },
                    {
                        "subject": "Code", "kind": "answer", "title": "First PR question",
                        "request": "Why did PR 42 change tests?", "result": "To drop sleeps.",
                        "links": ["https://github.com/example/repo/pull/42"],
                        "asked_at": "2026-12-25T09:00:00Z", "updated_at": "2026-12-25T09:05:00Z",
                    },
                ]
            }, db, si)
            store["items"][0]["status"] = "seen"
            store["items"][0]["seen_at"] = "2026-12-25T10:00:00Z"

            UR.apply_ops(store, {
                "adds": [
                    {
                        "subject": "Homelab", "kind": "doc", "title": "Plan",
                        "request": "Newer plan", "result": "Short fix.",
                        "links": ["https://shartifacts.example.invalid/view/p1"],
                        "asked_at": "2026-12-26T01:00:00Z", "updated_at": "2026-12-26T01:05:00Z",
                    },
                    {
                        "subject": "Code", "kind": "answer", "title": "Second PR question",
                        "request": "Did PR 42 touch macOS?", "result": "No.",
                        "links": ["https://github.com/example/repo/pull/42"],
                        "asked_at": "2026-12-26T02:00:00Z", "updated_at": "2026-12-26T02:05:00Z",
                    },
                ],
                "updates": [
                    {
                        "id": "m-0001", "result": "Stale older version.",
                        "links": ["https://shartifacts.example.invalid/view/p0"],
                        "updated_at": "2026-12-25T07:00:00Z",
                    },
                    {
                        "id": "m-0001", "result": "Newest v3.",
                        "links": ["https://shartifacts.example.invalid/view/p3"],
                        "updated_at": "2026-12-26T03:00:00Z",
                    },
                ],
            }, db, si)
            m1 = store["items"][0]
            self.assertEqual(m1["status"], "unread")
            self.assertEqual(m1["result"], "Newest v3.")
            self.assertEqual(m1["links"][0], "https://shartifacts.example.invalid/view/p3")
            self.assertIn("https://shartifacts.example.invalid/view/p1", m1["links"])
            self.assertEqual(len(store["items"]), 3, "two distinct questions sharing a GitHub PR link must stay separate")

    def test_notice_fully_promoted_keeps_mixed_routine_notices(self):
        promoted = [{"subject": "Audits", "title": "Garden audit", "request": "Audit garden", "result": "All clear.", "links": ["https://shartifacts.example.invalid/view/aud1"]}]
        self.assertTrue(UR.notice_fully_promoted("Garden audit ready: https://shartifacts.example.invalid/view/aud1", promoted))
        self.assertFalse(UR.notice_fully_promoted(
            "Garden audit ready: https://shartifacts.example.invalid/view/aud1. Unrelated backup job failed on the north server.",
            promoted,
        ))


class JourneyAndParityTests(unittest.TestCase):
    blood_bin: Path | None = None

    @classmethod
    def setUpClass(cls):
        prebuilt = os.environ.get("UNREAD_RESULTS_BIN", "").strip()
        if prebuilt:
            p = Path(prebuilt)
            if not p.is_file() or not os.access(p, os.X_OK):
                raise AssertionError(f"UNREAD_RESULTS_BIN is not executable: {prebuilt}")
            cls.blood_bin = p
            return
        blood = os.environ.get("BLOOD_BIN") or shutil.which("blood") or str(Path.home() / ".local/bin/blood")
        if Path(blood).is_file() and os.access(blood, os.X_OK):
            bdir = Path(tempfile.mkdtemp(prefix="ur-blood-bin-"))
            out = bdir / "unread-results"
            done = subprocess.run(
                [blood, "--db", str(bdir / "db"), "build", "--release", "-o", str(out)],
                cwd=str(REPO / "blood/unread-results"),
                capture_output=True, text=True, timeout=180,
            )
            if done.returncode == 0 and out.is_file():
                cls.blood_bin = out
            elif os.environ.get("BLOOD_BIN"):
                raise AssertionError(f"blood build failed: {done.stderr}\n{done.stdout}")

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ur-test-"))
        self.t3_home = self.tmp / "t3"
        self.db = self.t3_home / "userdata/statev2.sqlite"
        self.sign_in = self.tmp / "owner-sign-in"
        self.sign_in.write_text("voice-client-99\n", encoding="utf-8")
        add_msg(self.t3_home, "owner-typed-1", "thread-main", "user", "2026-12-26T08:05:00Z", "seen all", "user")
        add_msg(self.t3_home, "owner-old-predate", "thread-main", "user", "2026-12-26T07:00:00Z", "seen 1", "user")
        add_msg(self.t3_home, "owner-other-thread", "thread-other", "user", "2026-12-26T08:05:00Z", "seen 1", "user")
        add_msg(self.t3_home, "message:mcp:client%3Avoice-client-99:v-all", "thread-main", "user", "2026-12-26T08:06:00Z", "seen all", "agent")
        add_msg(self.t3_home, "message:mcp:client%3Avoice-client-99:v-hl", "thread-main", "user", "2026-12-26T08:06:30Z", "seen Homelab", "agent")
        add_msg(self.t3_home, "message:mcp:client%3Avoice-client-99:v-bk", "thread-main", "user", "2026-12-26T08:08:00Z", "seen backlog", "agent")
        add_msg(self.t3_home, "message:mcp:client%3Awrong-client-77:bad", "thread-main", "user", "2026-12-26T08:07:00Z", "From Stranger", "agent")
        add_msg(self.t3_home, "agent-msg-1", "thread-main", "user", "2026-12-26T08:07:00Z", "From Coordinator", "agent")
        con = sqlite3.connect(str(self.db))
        con.execute("PRAGMA journal_mode=WAL")
        con.commit()
        con.close()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_cli(self, runner: list[str], args: list[str], state: Path | None = None, log: Path | None = None, now: str = NOW):
        env = dict(
            os.environ,
            UNREAD_RESULTS_STATE=str(state or (self.tmp / "state.json")),
            UNREAD_RESULTS_LOG=str(log or (self.tmp / "log.jsonl")),
            UNREAD_RESULTS_NOW=now,
            FLEET_VIEW_T3_DB=str(self.db),
            UNREAD_RESULTS_SIGN_IN=str(self.sign_in),
            UNREAD_RESULTS_PY=str(PY_SCRIPT),
            T3CODE_THREAD_ID="thread-main",
        )
        return subprocess.run(runner + args, capture_output=True, text=True, env=env, timeout=30)

    def runners(self) -> list[tuple[str, list[str]]]:
        out = [("python", [sys.executable, "-I", str(PY_SCRIPT)])]
        if self.blood_bin is not None:
            out.append(("blood", [str(self.blood_bin)]))
        return out

    def _seed_store(self, path: Path) -> None:
        store = {
            "version": 1, "seq": 4, "cursors": {}, "backlog": None, "last_shown": {},
            "items": [
                {
                    "id": "m-0001", "subject": "TextFold", "kind": "answer", "title": "What is TextFold",
                    "request": "What is TextFold?", "result": "Free tool that shrinks long papers into summaries.",
                    "links": [], "asked_at": "2026-12-25T08:05:00Z", "asked_message_id": "ask-tf",
                    "updated_at": "2026-12-25T08:08:00Z", "recorded_at": "2026-12-25T08:08:00Z",
                    "source_message_id": "ans-tf", "in_backlog": False, "status": "unread",
                    "seen_at": None, "seen_message_id": None, "seen_how": None, "restored_at": None,
                },
                {
                    "id": "m-0002", "subject": "Homelab", "kind": "doc", "title": "Homelab plan",
                    "request": "Share the homelab plan",
                    "result": "A very long older report summary with an em-dash right near the boundary — café’s smart quotes keep going past one hundred twenty characters without crashing.",
                    "links": ["https://shartifacts.example.invalid/a/plan2", "https://shartifacts.example.invalid/a/plan1"],
                    "asked_at": "2026-12-25T07:00:00Z", "asked_message_id": "ask-hl",
                    "updated_at": "2026-12-25T07:05:00Z", "recorded_at": "2026-12-25T07:05:00Z",
                    "source_message_id": "ans-hl", "in_backlog": False, "status": "unread",
                    "seen_at": None, "seen_message_id": None, "seen_how": None, "restored_at": None,
                },
                {
                    "id": "m-0003", "subject": "Homelab", "kind": "answer", "title": "Dell test speed",
                    "request": "Why is Dell slower?", "result": "286s vs 126s on GitHub.",
                    "links": [], "asked_at": "2026-12-25T07:00:00Z", "asked_message_id": "ask-d",
                    "updated_at": "2026-12-25T07:10:00Z", "recorded_at": "2026-12-25T07:10:00Z",
                    "source_message_id": "ans-d", "in_backlog": False, "status": "unread",
                    "seen_at": None, "seen_message_id": None, "seen_how": None, "restored_at": None,
                },
                {
                    "id": "m-0004", "subject": "Allowances", "kind": "answer", "title": "Fresh post-backlog item",
                    "request": "Fresh question?", "result": "Fresh answer.",
                    "links": [], "asked_at": "2026-12-26T07:50:00Z", "asked_message_id": "ask-f",
                    "updated_at": "2026-12-26T07:55:00Z", "recorded_at": "2026-12-26T07:55:00Z",
                    "source_message_id": "ans-f", "in_backlog": False, "status": "unread",
                    "seen_at": None, "seen_message_id": None, "seen_how": None, "restored_at": None,
                },
            ],
        }
        path.write_text(json.dumps(store, indent=2) + "\n", encoding="utf-8")
        path.chmod(0o600)

    def test_full_journey_and_byte_for_byte_parity_including_wal_live_writer(self):
        add_msg(self.t3_home, "owner-wal-live", "thread-main", "user", "2026-12-26T08:09:00Z", "seen 1", "user")
        wal_writer = sqlite3.connect(str(self.db))
        try:
            wal_writer.execute("BEGIN IMMEDIATE")
            outputs: dict[str, dict[str, tuple[int, str]]] = {}
            for name, runner in self.runners():
                st = self.tmp / f"state-{name}.json"
                lg = self.tmp / f"log-{name}.jsonl"
                self._seed_store(st)
                rec: dict[str, tuple[int, str]] = {}

                r_help = self.run_cli(runner, ["--help"], state=st, log=lg)
                rec["help"] = (r_help.returncode, r_help.stdout)

                r_render = self.run_cli(runner, ["render", "--since", "2026-12-25T08:30:00Z", "--save-shown"], state=st, log=lg)
                self.assertEqual(r_render.returncode, 0, r_render.stderr)
                rec["render"] = (r_render.returncode, r_render.stdout)
                self.assertIn("1. Fresh post-backlog item", r_render.stdout)
                self.assertIn("2. Homelab plan —", r_render.stdout)
                self.assertIn("… https://shartifacts.example.invalid/a/plan2", r_render.stdout)
                self.assertIn('- TextFold, 1 unread, oldest 25 December; say "show TextFold"', r_render.stdout)
                self.assertEqual(stat.S_IMODE(st.stat().st_mode), 0o600)

                self.assertEqual(self.run_cli(runner, ["seen", "1", "--owner-message", "agent-msg-1"], state=st, log=lg).returncode, 2)
                self.assertEqual(self.run_cli(runner, ["seen", "1", "--owner-message", "owner-other-thread"], state=st, log=lg).returncode, 2)
                self.assertEqual(self.run_cli(runner, ["seen", "1", "--owner-message", "owner-old-predate"], state=st, log=lg).returncode, 2)
                r_bad_sign = self.run_cli(runner, ["seen", "1", "--owner-message", "message:mcp:client%3Awrong-client-77:bad"], state=st, log=lg)
                self.assertEqual(r_bad_sign.returncode, 2)
                self.assertNotIn("wrong-client-77", r_bad_sign.stderr)

                r_seen1 = self.run_cli(runner, ["seen", "1", "--owner-message", "owner-wal-live"], state=st, log=lg)
                self.assertEqual(r_seen1.returncode, 0, r_seen1.stderr)
                rec["seen1"] = (r_seen1.returncode, r_seen1.stdout)

                r_show = self.run_cli(runner, ["show", "TextFold", "--save-shown"], state=st, log=lg)
                self.assertEqual(r_show.returncode, 0, r_show.stderr)
                rec["show"] = (r_show.returncode, r_show.stdout)
                self.assertIn("What is TextFold?", r_show.stdout)

                self.assertEqual(
                    self.run_cli(runner, ["seen", "all", "--owner-message", "message:mcp:client%3Avoice-client-99:v-hl"], state=st, log=lg).returncode,
                    2,
                    "voice message saying 'seen Homelab' must not clear TextFold list",
                )

                r_voice = self.run_cli(runner, ["seen", "all", "--owner-message", "message:mcp:client%3Avoice-client-99:v-all"], state=st, log=lg)
                self.assertEqual(r_voice.returncode, 0, r_voice.stderr)
                rec["seen_voice"] = (r_voice.returncode, r_voice.stdout)

                r_empty = self.run_cli(runner, ["show", "NonexistentSubject", "--save-shown"], state=st, log=lg)
                self.assertEqual(r_empty.returncode, 0, r_empty.stderr)
                rec["show_empty"] = (r_empty.returncode, r_empty.stdout)
                self.assertEqual(
                    self.run_cli(runner, ["seen", "all", "--owner-message", "owner-typed-1"], state=st, log=lg).returncode,
                    2,
                    "empty show --save-shown must clear last_shown",
                )

                r_unseen = self.run_cli(runner, ["unseen", "m-0001"], state=st, log=lg)
                self.assertEqual(r_unseen.returncode, 0, r_unseen.stderr)
                rec["unseen"] = (r_unseen.returncode, r_unseen.stdout)
                r_after_unseen = self.run_cli(runner, ["show", "TextFold"], state=st, log=lg)
                self.assertIn("What is TextFold?", r_after_unseen.stdout)

                r_bp = self.run_cli(runner, ["backlog-page", "--before", "2026-12-25T23:59:59Z"], state=st, log=lg)
                self.assertEqual(r_bp.returncode, 0, r_bp.stderr)
                rec["backlog-page"] = (r_bp.returncode, r_bp.stdout)
                self.assertNotIn("Fresh post-backlog item", r_bp.stdout)

                r_bp_set = self.run_cli(
                    runner,
                    ["backlog-page", "--before", "2026-12-25T23:59:59Z", "--set-url", "https://shartifacts.example.invalid/view/bk99"],
                    state=st, log=lg,
                )
                self.assertEqual(r_bp_set.returncode, 0, r_bp_set.stderr)
                rec["backlog-set"] = (r_bp_set.returncode, r_bp_set.stdout)
                self.assertIn("3 unread items", r_bp_set.stdout)

                r_seen_bk = self.run_cli(runner, ["seen", "--backlog", "--owner-message", "message:mcp:client%3Avoice-client-99:v-bk"], state=st, log=lg)
                self.assertEqual(r_seen_bk.returncode, 0, r_seen_bk.stderr)
                rec["seen_backlog"] = (r_seen_bk.returncode, r_seen_bk.stdout)
                self.assertEqual(r_seen_bk.stdout, "Cleared 3 items.\n")

                log_text = lg.read_text(encoding="utf-8")
                self.assertNotIn("wrong-client-77", log_text)
                self.assertNotIn("What is TextFold", log_text)
                log_rows = [json.loads(l) for l in log_text.splitlines()]
                seen_ok = [r for r in log_rows if r["action"] == "seen" and r["outcome"] == "ok"]
                self.assertTrue(all(r.get("thread") == "thread-main" and r.get("item_ids") for r in seen_ok))

                outputs[name] = rec
        finally:
            wal_writer.rollback()
            wal_writer.close()

        if "blood" in outputs:
            self.assertEqual(outputs["blood"], outputs["python"])

    def test_sync_scrubs_fails_closed_rescues_long_agent_updates_and_old_main_thread(self):
        add_msg(self.t3_home, "m-old-1", "thread-old-main", "user", "2026-12-26T06:00:00Z", "Old thread question?", "user")
        add_msg(self.t3_home, "m-old-2", "thread-old-main", "assistant", "2026-12-26T06:01:00Z", "Old thread answer arrived before thread switch.")
        long_filler = "Background detail line. " * 200
        add_msg(
            self.t3_home, "coord-long", "thread-new-main", "user", "2026-12-26T07:00:00Z",
            "Agent update: " + long_filler + "\nYour report about slow starts went to the makers on 24 December.",
            "agent",
        )
        add_msg(self.t3_home, "m-ask-1", "thread-new-main", "user", "2026-12-26T07:01:00Z", "What is on acme-work-computer?", "user")
        add_msg(
            self.t3_home, "m-ans-1", "thread-new-main", "assistant", "2026-12-26T07:02:00Z",
            "Nothing from acme-work-computer changes. Report: https://shartifacts.example.invalid/view/rep99",
        )
        add_msg(self.t3_home, "m-seen-cmd", "thread-new-main", "user", "2026-12-26T07:05:00Z", "seen all", "user")

        st = self.tmp / "sync-state.json"
        lg = self.tmp / "sync-log.jsonl"
        st.write_text(json.dumps({
            "version": 1, "seq": 0,
            "cursors": {"thread-old-main": {"created_at": "2026-12-26T05:00:00Z", "message_id": "m-old-0"}},
            "backlog": None, "last_shown": {}, "items": [],
        }), encoding="utf-8")

        missing_scrub_env = dict(
            os.environ,
            UNREAD_RESULTS_SCRUB_TERMS=str(self.tmp / "does-not-exist"),
            UNREAD_RESULTS_STATE=str(st),
            UNREAD_RESULTS_LOG=str(lg),
            FLEET_VIEW_T3_DB=str(self.db),
            UNREAD_RESULTS_SIGN_IN=str(self.sign_in),
        )
        r_fail = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-new-main", "--since", "2026-12-26T06:50:00Z"],
            capture_output=True, text=True, env=missing_scrub_env, timeout=30,
        )
        self.assertEqual(r_fail.returncode, 1, "missing explicit scrub terms file must fail closed")

        scrub_file = self.tmp / "private-scrub-terms"
        scrub_file.write_text("acme-work-computer\nAcmeCorp\n", encoding="utf-8")
        prompt_capture = self.tmp / "captured_prompts.txt"
        fake_runner = self.tmp / "fake-model.py"
        fake_runner.write_text(
            f"""#!/usr/bin/env python3
import json, sys
p = sys.stdin.read()
with open({str(prompt_capture)!r}, "a", encoding="utf-8") as f:
    f.write(p + "\\n===END===\\n")
adds, clears = [], []
if "SAFETY CHECK" in p:
    if "rep99" in p:
        adds.append({{"subject": "Work", "kind": "doc", "title": "Work report", "asked_message_id": "m-ask-1", "request": "What changes at work?", "result": "Nothing changes.", "links": ["https://shartifacts.example.invalid/view/rep99"], "source_message_id": "m-ans-1"}})
    if "slow starts" in p:
        adds.append({{"subject": "T3 reports", "kind": "answer", "title": "Slow starts report", "asked_message_id": "coord-long", "request": "Send slow-starts report", "result": "Went to the makers on 24 December.", "links": [], "source_message_id": "coord-long"}})
else:
    if "Old thread answer" in p:
        adds.append({{"subject": "Migration", "kind": "answer", "title": "Old thread result", "asked_message_id": "m-old-1", "request": "Old thread question?", "result": "Old thread answer arrived before thread switch.", "links": [], "source_message_id": "m-old-2"}})
    if "m-seen-cmd" in p:
        clears.append({{"id": "m-0001", "seen_message_id": "m-seen-cmd"}})
print(json.dumps({{"adds": adds, "updates": [], "clears": clears, "cost_usd": 0.001}}))
""",
            encoding="utf-8",
        )
        fake_runner.chmod(0o755)
        env = dict(
            os.environ,
            UNREAD_RESULTS_RUNNER=f"{sys.executable} {fake_runner}",
            UNREAD_RESULTS_MODEL="test-small-model",
            UNREAD_RESULTS_STATE=str(st),
            UNREAD_RESULTS_LOG=str(lg),
            UNREAD_RESULTS_SCRUB_TERMS=str(scrub_file),
            FLEET_VIEW_T3_DB=str(self.db),
            UNREAD_RESULTS_SIGN_IN=str(self.sign_in),
            UNREAD_RESULTS_NOW=NOW,
        )
        done = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-new-main", "--since", "2026-12-26T06:50:00Z"],
            capture_output=True, text=True, env=env, timeout=30,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        captured = prompt_capture.read_text(encoding="utf-8")
        self.assertNotIn("acme", captured.lower())
        self.assertIn("[REDACTED_PRIVATE]", captured)
        saved = json.loads(st.read_text(encoding="utf-8"))
        titles = {it["title"]: it for it in saved["items"]}
        self.assertIn("Old thread result", titles)
        self.assertIn("Slow starts report", titles)
        self.assertIn("Work report", titles)
        self.assertEqual(titles["Old thread result"]["status"], "unread", "'seen all' in sync must never auto-clear unread items")

    def test_sync_saves_per_chunk_and_preserves_concurrent_seen(self):
        big = "Filler text. " * 500
        add_msg(self.t3_home, "c1-ask", "thread-chunks", "user", "2026-12-26T07:00:00Z", "First chunk ask? " + big, "user")
        add_msg(self.t3_home, "c1-ans", "thread-chunks", "assistant", "2026-12-26T07:01:00Z", "First chunk answer. " + big)
        add_msg(self.t3_home, "c2-ask", "thread-chunks", "user", "2026-12-26T07:10:00Z", "Second chunk ask? " + big, "user")
        add_msg(self.t3_home, "c2-ans", "thread-chunks", "assistant", "2026-12-26T07:11:00Z", "Second chunk answer. " + big)
        add_msg(self.t3_home, "c-seen", "thread-chunks", "user", "2026-12-26T08:15:00Z", "seen 1", "user")

        st = self.tmp / "chunk-state.json"
        lg = self.tmp / "chunk-log.jsonl"
        fake_runner = self.tmp / "chunk-model.py"
        fake_runner.write_text(
            f"""#!/usr/bin/env python3
import json, os, subprocess, sys
p = sys.stdin.read()
if "Second chunk" in p:
    # Simulate a concurrent owner 'render --save-shown' + 'seen 1' while chunk 2 is in flight!
    env = dict(os.environ, T3CODE_THREAD_ID="thread-chunks", UNREAD_RESULTS_NOW="2026-12-26T08:10:00Z")
    subprocess.run([sys.executable, "-I", {str(PY_SCRIPT)!r}, "render", "--save-shown", "--state", {str(st)!r}, "--log", {str(lg)!r}], check=True, env=env, stdout=subprocess.DEVNULL)
    subprocess.run([sys.executable, "-I", {str(PY_SCRIPT)!r}, "seen", "1", "--owner-message", "c-seen", "--state", {str(st)!r}, "--log", {str(lg)!r}], check=True, env=env, stdout=subprocess.DEVNULL)
    print(json.dumps({{"adds": [{{"subject": "Chunks", "kind": "answer", "title": "Chunk two", "asked_message_id": "c2-ask", "request": "Second chunk ask?", "result": "Second chunk answer.", "links": [], "source_message_id": "c2-ans"}}], "updates": [], "clears": [], "cost_usd": 0.001}}))
else:
    print(json.dumps({{"adds": [{{"subject": "Chunks", "kind": "answer", "title": "Chunk one", "asked_message_id": "c1-ask", "request": "First chunk ask?", "result": "First chunk answer.", "links": [], "source_message_id": "c1-ans"}}], "updates": [], "clears": [], "cost_usd": 0.001}}))
""",
            encoding="utf-8",
        )
        fake_runner.chmod(0o755)
        env = dict(
            os.environ,
            UNREAD_RESULTS_RUNNER=f"{sys.executable} {fake_runner}",
            UNREAD_RESULTS_MODEL="test-small-model",
            UNREAD_RESULTS_STATE=str(st),
            UNREAD_RESULTS_LOG=str(lg),
            FLEET_VIEW_T3_DB=str(self.db),
            UNREAD_RESULTS_SIGN_IN=str(self.sign_in),
            UNREAD_RESULTS_NOW=NOW,
        )
        done = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-chunks", "--since", "2026-12-26T06:50:00Z"],
            capture_output=True, text=True, env=env, timeout=30,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        saved = json.loads(st.read_text(encoding="utf-8"))
        by_title = {it["title"]: it for it in saved["items"]}
        self.assertEqual(by_title["Chunk one"]["status"], "seen", "concurrent seen during chunk 2 must not be clobbered")
        self.assertEqual(by_title["Chunk two"]["status"], "unread")
        self.assertEqual(saved["cursors"]["thread-chunks"]["message_id"], "c-seen")

        st2 = self.tmp / "chunk-fail-state.json"
        fail_runner = self.tmp / "chunk-fail-model.py"
        fail_runner.write_text(
            """#!/usr/bin/env python3
import json, sys
p = sys.stdin.read()
if "Second chunk" in p:
    sys.stderr.write("simulated timeout on chunk 2\\n")
    sys.exit(1)
print(json.dumps({"adds": [{"subject": "Chunks", "kind": "answer", "title": "Chunk one", "asked_message_id": "c1-ask", "request": "First chunk ask?", "result": "First chunk answer.", "links": [], "source_message_id": "c1-ans"}], "updates": [], "clears": [], "cost_usd": 0.001}))
""",
            encoding="utf-8",
        )
        fail_runner.chmod(0o755)
        env2 = dict(env, UNREAD_RESULTS_RUNNER=f"{sys.executable} {fail_runner}", UNREAD_RESULTS_STATE=str(st2))
        done2 = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-chunks", "--since", "2026-12-26T06:50:00Z"],
            capture_output=True, text=True, env=env2, timeout=30,
        )
        self.assertEqual(done2.returncode, 1)
        saved2 = json.loads(st2.read_text(encoding="utf-8"))
        self.assertEqual(len(saved2["items"]), 1, "chunk 1 must already be persisted even when chunk 2 fails")
        self.assertEqual(saved2["cursors"]["thread-chunks"]["message_id"], "c1-ans")


if __name__ == "__main__":
    unittest.main()
