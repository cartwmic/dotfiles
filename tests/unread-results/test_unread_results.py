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
        lines, shown, versions = UR.render_catchup(store, "2026-12-26T06:29:00Z", "main")
        text = "\n".join(lines)
        self.assertIn("## New answers, results and news", text)
        self.assertIn("1. Codex pace — Will Codex last?", text)
        self.assertIn("## Older unread reports, pages and files", text)
        self.assertIn("2. AlphaSignal review — Not worth it; 0 of 10 saved posts. https://shartifacts.example.invalid/view/a1", text)
        self.assertIn('- Homelab, 1 unread, oldest 25 December; say "show Homelab"', text)
        self.assertIn('- 19 December backlog: 1 unread (1 pages/files/trials, 0 answers & results) — https://shartifacts.example.invalid/view/bk1; say "seen <subject>" or "seen backlog"', text)
        self.assertEqual(shown, ["m-0003", "m-0001"])
        self.assertEqual(versions["m-0002"], "2026-12-25T07:10:00Z")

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

    def test_apply_ops_keeps_distinct_questions_sharing_hosted_page_preserves_stale_links_and_reopens_against_seen_version(self):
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
                        "asked_at": "2026-12-25T08:00:00Z", "updated_at": "2026-12-25T09:50:00Z",
                    },
                    {
                        "subject": "Reports", "kind": "answer", "title": "Waiting PDF",
                        "request": "Send the audit PDF", "result": "Waiting — no answer yet.",
                        "links": [],
                        "asked_at": "2026-12-25T09:00:00Z", "updated_at": "2026-12-25T09:00:00Z",
                    },
                ]
            }, db, si)
            store["items"][0]["status"] = "seen"
            store["items"][0]["seen_at"] = "2026-12-25T10:30:00Z"
            store["items"][0]["seen_version_at"] = "2026-12-25T09:50:00Z"

            UR.apply_ops(store, {
                "adds": [
                    {
                        "subject": "Homelab", "kind": "answer", "title": "Plan cost question",
                        "request": "What does the plan cost?", "result": "About twenty dollars.",
                        "links": ["https://shartifacts.example.invalid/view/p1"],
                        "asked_at": "2026-12-25T11:00:00Z", "updated_at": "2026-12-25T11:05:00Z",
                    },
                    {
                        "subject": "Homelab", "kind": "answer", "title": "Plan ship date",
                        "request": "When does the plan ship?", "result": "Next Tuesday.",
                        "links": ["https://shartifacts.example.invalid/view/p1"],
                        "asked_at": "2026-12-25T11:10:00Z", "updated_at": "2026-12-25T11:15:00Z",
                    },
                ],
                "updates": [
                    {
                        "id": "m-0001", "result": "Correction arriving before owner replied seen.",
                        "links": ["https://shartifacts.example.invalid/view/p2"],
                        "updated_at": "2026-12-25T10:20:00Z",
                    },
                    {
                        "id": "m-0001", "result": "Stale older version must not overwrite result.",
                        "links": ["https://shartifacts.example.invalid/view/p0"],
                        "updated_at": "2026-12-25T07:00:00Z",
                    },
                    {
                        "id": "m-0002", "kind": "doc", "result": "PDF ready.",
                        "links": ["https://files.example.invalid/audit.pdf?dl=1"],
                        "updated_at": "2026-12-25T12:00:00Z",
                    },
                ],
            }, db, si)
            m1, m2 = store["items"][0], store["items"][1]
            self.assertEqual(m1["status"], "unread", "correction at 10:20 > seen_version_at 09:50 must reopen even when seen_at is 10:30")
            self.assertEqual(m1["result"], "Correction arriving before owner replied seen.")
            self.assertEqual(m1["links"], [
                "https://shartifacts.example.invalid/view/p2",
                "https://shartifacts.example.invalid/view/p1",
                "https://shartifacts.example.invalid/view/p0",
            ], "newest link first and stale delivery's older link preserved at end")
            self.assertEqual(m2["kind"], "doc")
            self.assertTrue(UR.is_doc_item(m2))
            self.assertEqual(len(store["items"]), 4, "two distinct questions citing a hosted shartifacts page must never overwrite the report or each other")
            self.assertEqual(store["items"][2]["request"], "What does the plan cost?")
            self.assertEqual(store["items"][3]["request"], "When does the plan ship?")

    def test_uncovered_notice_sentences_never_drops_short_or_word_overlapping_news(self):
        promoted = [{
            "subject": "Homelab", "title": "Homelab backup audit",
            "request": "Homelab backup audit", "result": "Homelab backup audit is ready.",
            "links": ["https://shartifacts.example.invalid/view/aud1"],
        }]
        self.assertEqual(
            UR.uncovered_notice_sentences(
                "Homelab backup audit is ready: https://shartifacts.example.invalid/view/aud1",
                promoted,
            ),
            [],
        )
        self.assertEqual(
            UR.uncovered_notice_sentences(
                "Homelab backup audit is ready: https://shartifacts.example.invalid/view/aud1. The homelab backup failed last night and the disk is full.",
                promoted,
            ),
            ["The homelab backup failed last night and the disk is full."],
        )
        self.assertEqual(
            UR.uncovered_notice_sentences(
                "Homelab backup audit is ready: https://shartifacts.example.invalid/view/aud1. Deploy failed.",
                promoted,
            ),
            ["Deploy failed."],
        )
        split_items = [
            {"subject": "Audits", "title": "Backup audit", "request": "Backup audit", "result": "Backup audit ready.", "links": []},
            {"subject": "Audits", "title": "Restore status", "request": "Restore", "result": "Restore failed.", "links": []},
        ]
        self.assertEqual(
            UR.uncovered_notice_sentences(
                "Backup audit ready. Restore failed. Backup failed. 1 of 3.",
                split_items,
            ),
            ["Backup failed.", "1 of 3."],
            "per-item matching must catch 'Backup failed.' even when 'backup' and 'failed' appear in separate items, and must keep '1 of 3.'",
        )
        single_overlapping = [{
            "subject": "Audits", "title": "Backup audit", "request": "Backup audit",
            "result": "Backup audit is ready but the restore failed.", "links": [],
        }]
        self.assertIn(
            "Backup failed.",
            UR.uncovered_notice_sentences(
                "Backup audit ready. Restore failed. Backup failed.",
                single_overlapping,
            ),
            "contiguous sentence check must catch 'Backup failed.' even when one item has both 'backup' and 'failed'",
        )
        no_failed = [{
            "subject": "Audits", "title": "Backup audit", "request": "Backup audit",
            "result": "Backup audit ready: no failed checks.", "links": [],
        }]
        self.assertEqual(
            UR.uncovered_notice_sentences(
                "Backup audit ready: no failed checks. Backup failed.",
                no_failed,
            ),
            ["Backup failed."],
        )
        self.assertEqual(
            UR.uncovered_notice_sentences(
                "Backup failed. Waiting for a replacement disk before backups can run.",
                [],
            ),
            ["Backup failed.", "Waiting for a replacement disk before backups can run."],
            "sentences starting with 'Waiting for' must never be stripped by boilerplate regex",
        )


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
        self.scrub_file = self.tmp / "private-scrub-terms"
        self.scrub_file.write_text("acme-work-computer\nAcmeCorp\n", encoding="utf-8")
        add_msg(
            self.t3_home, "main-reply-catchup", "thread-main", "assistant", "2026-12-26T08:03:00Z",
            "1. Fresh post-backlog item — Fresh answer.\n2. Homelab plan — https://shartifacts.example.invalid/a/plan2",
        )
        add_msg(self.t3_home, "owner-typed-all", "thread-main", "user", "2026-12-26T08:05:00Z", "seen all", "user")
        add_msg(self.t3_home, "owner-typed-1", "thread-main", "user", "2026-12-26T08:05:30Z", "seen 1", "user")
        add_msg(self.t3_home, "owner-vote", "thread-main", "user", "2026-12-26T08:05:45Z", "1 yes", "user")
        add_msg(
            self.t3_home, "owner-all-but-pages", "thread-main", "user", "2026-12-26T08:05:50Z",
            "9 yes 10 i'd like everything to remain until explicitly acked from me. ack the new since last catch up. ack in progress. ack seen, all but the pages.",
            "user",
        )
        add_msg(self.t3_home, "owner-except-2", "thread-main", "user", "2026-12-26T08:05:52Z", "seen all except 2", "user")
        add_msg(self.t3_home, "owner-keep-2-after", "thread-main", "user", "2026-12-26T08:05:53Z", "Seen all. Keep 2.", "user")
        add_msg(self.t3_home, "owner-keep-2-before", "thread-main", "user", "2026-12-26T08:05:53Z", "Keep 2. Seen all.", "user")
        add_msg(self.t3_home, "owner-havent-seen-2", "thread-main", "user", "2026-12-26T08:05:54Z", "I haven't seen 2 yet", "user")
        add_msg(self.t3_home, "owner-dont-clear-2", "thread-main", "user", "2026-12-26T08:05:54Z", "Don't clear 2", "user")
        add_msg(self.t3_home, "owner-except-reports", "thread-main", "user", "2026-12-26T08:05:54Z", "Seen all except the reports", "user")
        add_msg(self.t3_home, "owner-sub-except-plan", "thread-main", "user", "2026-12-26T08:05:54Z", "Seen Homelab except the plan", "user")
        add_msg(self.t3_home, "owner-blood-keep-homelab", "thread-main", "user", "2026-12-26T08:05:54Z", "Seen Blood, keep Homelab", "user")
        add_msg(self.t3_home, "owner-vote-no-then-all", "thread-main", "user", "2026-12-26T08:05:54Z", "1 yes 2 no. seen all", "user")
        add_msg(self.t3_home, "owner-question-read", "thread-main", "user", "2026-12-26T08:05:55Z", "Have you read 2?", "user")
        add_msg(self.t3_home, "owner-question-seen", "thread-main", "user", "2026-12-26T08:05:56Z", "Have you seen 1?", "user")
        add_msg(self.t3_home, "owner-old-predate", "thread-main", "user", "2026-12-26T07:00:00Z", "seen 1", "user")
        add_msg(self.t3_home, "owner-other-thread", "thread-other", "user", "2026-12-26T08:05:00Z", "seen 1", "user")
        add_msg(
            self.t3_home, "main-reply-textfold", "thread-main", "assistant", "2026-12-26T08:05:58Z",
            "1. What is TextFold — Free tool that shrinks long papers into summaries.",
        )
        add_msg(self.t3_home, "message:mcp:client%3Avoice-client-99:v-all", "thread-main", "user", "2026-12-26T08:06:00Z", "seen all", "agent")
        add_msg(self.t3_home, "message:mcp:client%3Avoice-client-99:v-hl", "thread-main", "user", "2026-12-26T08:06:30Z", "seen Homelab", "agent")
        add_msg(self.t3_home, "main-reply-empty-show", "thread-main", "assistant", "2026-12-26T08:07:30Z", "No unread items for NonexistentSubject.")
        add_msg(self.t3_home, "owner-after-empty", "thread-main", "user", "2026-12-26T08:07:45Z", "seen all", "user")
        add_msg(self.t3_home, "owner-bk-except", "thread-main", "user", "2026-12-26T08:07:55Z", "seen backlog except 2", "user")
        add_msg(self.t3_home, "message:mcp:client%3Avoice-client-99:v-bk", "thread-main", "user", "2026-12-26T08:08:00Z", "seen backlog", "agent")
        add_msg(self.t3_home, "message:mcp:client%3Awrong-client-77:bad", "thread-main", "user", "2026-12-26T08:07:00Z", "seen 1", "agent")
        add_msg(self.t3_home, "agent-msg-1", "thread-main", "user", "2026-12-26T08:07:00Z", "seen 1", "agent")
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
            UNREAD_RESULTS_SCRUB_TERMS=str(self.scrub_file),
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
                    "seen_at": None, "seen_version_at": None, "seen_message_id": None, "seen_how": None, "restored_at": None,
                },
                {
                    "id": "m-0002", "subject": "Homelab", "kind": "doc", "title": "Homelab plan",
                    "request": "Share the homelab plan",
                    "result": "A very long older report summary with an em-dash right near the boundary — café’s smart quotes keep going past one hundred twenty characters without crashing.",
                    "links": ["https://shartifacts.example.invalid/a/plan2", "https://shartifacts.example.invalid/a/plan1"],
                    "asked_at": "2026-12-25T07:00:00Z", "asked_message_id": "ask-hl",
                    "updated_at": "2026-12-25T07:05:00Z", "recorded_at": "2026-12-25T07:05:00Z",
                    "source_message_id": "ans-hl", "in_backlog": False, "status": "unread",
                    "seen_at": None, "seen_version_at": None, "seen_message_id": None, "seen_how": None, "restored_at": None,
                },
                {
                    "id": "m-0003", "subject": "Homelab", "kind": "answer", "title": "Dell test speed",
                    "request": "Why is Dell slower?", "result": "286s vs 126s on GitHub.",
                    "links": [], "asked_at": "2026-12-25T07:00:00Z", "asked_message_id": "ask-d",
                    "updated_at": "2026-12-25T07:10:00Z", "recorded_at": "2026-12-25T07:10:00Z",
                    "source_message_id": "ans-d", "in_backlog": False, "status": "unread",
                    "seen_at": None, "seen_version_at": None, "seen_message_id": None, "seen_how": None, "restored_at": None,
                },
                {
                    "id": "m-0004", "subject": "Allowances", "kind": "answer", "title": "Fresh post-backlog item",
                    "request": "Fresh question?", "result": "Fresh answer.",
                    "links": [], "asked_at": "2026-12-26T07:50:00Z", "asked_message_id": "ask-f",
                    "updated_at": "2026-12-26T07:55:00Z", "recorded_at": "2026-12-26T07:55:00Z",
                    "source_message_id": "ans-f", "in_backlog": False, "status": "unread",
                    "seen_at": None, "seen_version_at": None, "seen_message_id": None, "seen_how": None, "restored_at": None,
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
                snap = self.tmp / f"snap-{name}.json"
                self._seed_store(st)
                rec: dict[str, tuple[int, str]] = {}

                r_help = self.run_cli(runner, ["--help"], state=st, log=lg)
                rec["help"] = (r_help.returncode, r_help.stdout)

                r_render = self.run_cli(
                    runner,
                    ["render", "--since", "2026-12-25T08:30:00Z", "--snapshot-out", str(snap), "--check-in-id", "chk-42"],
                    state=st, log=lg,
                )
                self.assertEqual(r_render.returncode, 0, r_render.stderr)
                rec["render"] = (r_render.returncode, r_render.stdout)
                self.assertIn("1. Fresh post-backlog item", r_render.stdout)
                self.assertIn("2. Homelab plan —", r_render.stdout)
                self.assertIn("… https://shartifacts.example.invalid/a/plan2", r_render.stdout)
                self.assertIn('- TextFold, 1 unread, oldest 25 December; say "show TextFold"', r_render.stdout)

                r_save = self.run_cli(runner, ["save-shown", "--snapshot", str(snap), "--check-in-id", "chk-42"], state=st, log=lg)
                self.assertEqual(r_save.returncode, 0, r_save.stderr)
                self.assertEqual(stat.S_IMODE(st.stat().st_mode), 0o600)

                self.assertEqual(self.run_cli(runner, ["seen", "1", "--owner-message", "agent-msg-1"], state=st, log=lg).returncode, 2)
                self.assertEqual(self.run_cli(runner, ["seen", "1", "--owner-message", "owner-other-thread"], state=st, log=lg).returncode, 2)
                self.assertEqual(self.run_cli(runner, ["seen", "1", "--owner-message", "owner-old-predate"], state=st, log=lg).returncode, 2)
                self.assertEqual(self.run_cli(runner, ["seen", "all", "--owner-message", "owner-typed-1"], state=st, log=lg).returncode, 2, "'seen 1' must never authorize 'seen all'")
                self.assertEqual(self.run_cli(runner, ["seen", "2", "--owner-message", "owner-typed-1"], state=st, log=lg).returncode, 2, "'seen 1' must never clear item 2")
                self.assertEqual(self.run_cli(runner, ["seen", "--subject", "Homelab", "--owner-message", "owner-typed-1"], state=st, log=lg).returncode, 2, "'seen 1' must never clear subject Homelab")
                self.assertEqual(self.run_cli(runner, ["seen", "--backlog", "--owner-message", "owner-typed-1"], state=st, log=lg).returncode, 2, "'seen 1' must never clear backlog")
                self.assertEqual(self.run_cli(runner, ["seen", "1", "--owner-message", "owner-vote"], state=st, log=lg).returncode, 2, "decision vote '1 yes' must never clear unread item")
                self.assertEqual(self.run_cli(runner, ["seen", "all", "--owner-message", "owner-all-but-pages"], state=st, log=lg).returncode, 2, "plain 'seen all' must refuse when owner excluded pages")
                self.assertEqual(self.run_cli(runner, ["seen", "all", "--except", "1", "--owner-message", "owner-all-but-pages"], state=st, log=lg).returncode, 2, "'all but the pages' must refuse --except 1 when item 2 is the page")
                self.assertEqual(self.run_cli(runner, ["seen", "all", "--except", "1", "--owner-message", "owner-except-2"], state=st, log=lg).returncode, 2, "'seen all except 2' must refuse --except 1")
                self.assertEqual(self.run_cli(runner, ["seen", "2", "--owner-message", "owner-except-2"], state=st, log=lg).returncode, 2, "'seen all except 2' must never clear item 2")
                self.assertEqual(self.run_cli(runner, ["seen", "all", "--owner-message", "owner-keep-2-after"], state=st, log=lg).returncode, 2, "'Seen all. Keep 2.' must refuse plain 'seen all'")
                self.assertEqual(self.run_cli(runner, ["seen", "all", "--owner-message", "owner-keep-2-before"], state=st, log=lg).returncode, 2, "'Keep 2. Seen all.' must refuse plain 'seen all'")
                self.assertEqual(self.run_cli(runner, ["seen", "2", "--owner-message", "owner-havent-seen-2"], state=st, log=lg).returncode, 2, "negated 'I haven't seen 2 yet' must refuse clearing 2")
                self.assertEqual(self.run_cli(runner, ["seen", "2", "--owner-message", "owner-dont-clear-2"], state=st, log=lg).returncode, 2, "negated 'Don't clear 2' must refuse clearing 2")
                self.assertEqual(self.run_cli(runner, ["seen", "all", "--owner-message", "owner-except-reports"], state=st, log=lg).returncode, 2, "'Seen all except the reports' must refuse plain 'seen all'")
                self.assertEqual(self.run_cli(runner, ["seen", "--subject", "Homelab", "--owner-message", "owner-sub-except-plan"], state=st, log=lg).returncode, 2, "'Seen Homelab except the plan' must refuse clearing Homelab")
                self.assertEqual(self.run_cli(runner, ["seen", "--subject", "Homelab", "--owner-message", "owner-blood-keep-homelab"], state=st, log=lg).returncode, 2, "'Seen Blood, keep Homelab' must refuse clearing Homelab")
                self.assertEqual(self.run_cli(runner, ["seen", "2", "--owner-message", "owner-question-read"], state=st, log=lg).returncode, 2, "question 'Have you read 2?' must never clear item 2")
                self.assertEqual(self.run_cli(runner, ["seen", "1", "--owner-message", "owner-question-seen"], state=st, log=lg).returncode, 2, "question 'Have you seen 1?' must never clear item 1")
                r_keep_after = self.run_cli(runner, ["seen", "all", "--except", "2", "--owner-message", "owner-keep-2-after"], state=st, log=lg)
                self.assertEqual(r_keep_after.returncode, 0, r_keep_after.stderr)
                self.assertEqual(r_keep_after.stdout, "Cleared 1 item.\n")
                self.assertEqual(self.run_cli(runner, ["unseen", "m-0004"], state=st, log=lg).returncode, 0)
                r_keep_before = self.run_cli(runner, ["seen", "all", "--except", "2", "--owner-message", "owner-keep-2-before"], state=st, log=lg)
                self.assertEqual(r_keep_before.returncode, 0, r_keep_before.stderr)
                self.assertEqual(r_keep_before.stdout, "Cleared 1 item.\n")
                self.assertEqual(self.run_cli(runner, ["unseen", "m-0004"], state=st, log=lg).returncode, 0)
                r_vote_no = self.run_cli(runner, ["seen", "all", "--owner-message", "owner-vote-no-then-all"], state=st, log=lg)
                self.assertEqual(r_vote_no.returncode, 0, r_vote_no.stderr)
                self.assertEqual(r_vote_no.stdout, "Cleared 2 items.\n")
                self.assertEqual(self.run_cli(runner, ["unseen", "m-0004"], state=st, log=lg).returncode, 0)
                self.assertEqual(self.run_cli(runner, ["unseen", "m-0002"], state=st, log=lg).returncode, 0)
                r_ex2 = self.run_cli(runner, ["seen", "all", "--except", "2", "--owner-message", "owner-except-2"], state=st, log=lg)
                self.assertEqual(r_ex2.returncode, 0, r_ex2.stderr)
                self.assertEqual(r_ex2.stdout, "Cleared 1 item.\n")
                self.assertEqual(self.run_cli(runner, ["unseen", "m-0004"], state=st, log=lg).returncode, 0)
                r_ex_pages = self.run_cli(runner, ["seen", "all", "--except-pages", "--owner-message", "owner-all-but-pages"], state=st, log=lg)
                self.assertEqual(r_ex_pages.returncode, 0, r_ex_pages.stderr)
                rec["seen_except_pages"] = (r_ex_pages.returncode, r_ex_pages.stdout)
                self.assertEqual(r_ex_pages.stdout, "Cleared 1 item.\n")
                self.assertEqual(self.run_cli(runner, ["unseen", "m-0004"], state=st, log=lg).returncode, 0)
                r_ex_rep = self.run_cli(runner, ["seen", "all", "--except-pages", "--owner-message", "owner-except-reports"], state=st, log=lg)
                self.assertEqual(r_ex_rep.returncode, 0, r_ex_rep.stderr)
                self.assertEqual(r_ex_rep.stdout, "Cleared 1 item.\n")
                self.assertEqual(self.run_cli(runner, ["unseen", "m-0004"], state=st, log=lg).returncode, 0)
                r_bad_sign = self.run_cli(runner, ["seen", "1", "--owner-message", "message:mcp:client%3Awrong-client-77:bad"], state=st, log=lg)
                self.assertEqual(r_bad_sign.returncode, 2)
                self.assertNotIn("wrong-client-77", r_bad_sign.stderr)

                r_unposted = self.run_cli(runner, ["show", "Homelab", "--save-shown"], state=st, log=lg, now="2026-12-26T08:04:00Z")
                self.assertEqual(r_unposted.returncode, 0, r_unposted.stderr)
                r_seen1 = self.run_cli(runner, ["seen", "1", "--owner-message", "owner-typed-1"], state=st, log=lg)
                self.assertEqual(r_seen1.returncode, 0, r_seen1.stderr)
                rec["seen1"] = (r_seen1.returncode, r_seen1.stdout)
                after_interrupted = json.loads(st.read_text(encoding="utf-8"))
                self.assertEqual(next(it["status"] for it in after_interrupted["items"] if it["id"] == "m-0004"), "seen", "seen 1 must clear item 1 of the delivered catch-up, not unposted Homelab")
                self.assertEqual(next(it["status"] for it in after_interrupted["items"] if it["id"] == "m-0003"), "unread", "unposted show Homelab must stay unread")

                r_show = self.run_cli(runner, ["show", "TextFold", "--save-shown"], state=st, log=lg, now="2026-12-26T08:05:57Z")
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

                r_empty = self.run_cli(runner, ["show", "NonexistentSubject", "--save-shown"], state=st, log=lg, now="2026-12-26T08:07:20Z")
                self.assertEqual(r_empty.returncode, 0, r_empty.stderr)
                rec["show_empty"] = (r_empty.returncode, r_empty.stdout)
                self.assertEqual(
                    self.run_cli(runner, ["seen", "all", "--owner-message", "owner-after-empty"], state=st, log=lg).returncode,
                    2,
                    "empty show --save-shown must clear last_shown",
                )

                r_unseen = self.run_cli(runner, ["unseen", "m-0001"], state=st, log=lg)
                self.assertEqual(r_unseen.returncode, 0, r_unseen.stderr)
                rec["unseen"] = (r_unseen.returncode, r_unseen.stdout)

                self.assertEqual(
                    self.run_cli(runner, ["backlog-page", "--set-url", "https://shartifacts.example.invalid/view/bk99"], state=st, log=lg).returncode,
                    2,
                    "backlog-page --set-url without --save-draft must fail closed",
                )

                r_bp = self.run_cli(runner, ["backlog-page", "--before", "2026-12-25T23:59:59Z", "--save-draft"], state=st, log=lg)
                self.assertEqual(r_bp.returncode, 0, r_bp.stderr)
                rec["backlog-page"] = (r_bp.returncode, r_bp.stdout)
                self.assertNotIn("Fresh post-backlog item", r_bp.stdout)

                loaded_mid = json.loads(st.read_text(encoding="utf-8"))
                loaded_mid["items"].append({
                    "id": "m-0005", "subject": "Late", "kind": "answer", "title": "Delayed pre-cutoff item",
                    "request": "Delayed ask?", "result": "Delayed answer.", "links": [],
                    "asked_at": "2026-12-24T12:00:00Z", "asked_message_id": "ask-late",
                    "updated_at": "2026-12-24T12:05:00Z", "recorded_at": "2026-12-26T08:03:00Z",
                    "source_message_id": "ans-late", "in_backlog": False, "status": "unread",
                    "seen_at": None, "seen_version_at": None, "seen_message_id": None, "seen_how": None, "restored_at": None,
                })
                st.write_text(json.dumps(loaded_mid, indent=2) + "\n", encoding="utf-8")

                r_bp_set = self.run_cli(
                    runner,
                    ["backlog-page", "--set-url", "https://shartifacts.example.invalid/view/bk99"],
                    state=st, log=lg,
                )
                self.assertEqual(r_bp_set.returncode, 0, r_bp_set.stderr)
                rec["backlog-set"] = (r_bp_set.returncode, r_bp_set.stdout)
                self.assertIn("3 unread items", r_bp_set.stdout, "late item not in saved draft must NOT be marked in_backlog")

                self.assertEqual(
                    self.run_cli(runner, ["seen", "--backlog", "--owner-message", "owner-bk-except"], state=st, log=lg).returncode,
                    2,
                    "'seen backlog except 2' must refuse clearing the whole backlog",
                )

                r_seen_bk = self.run_cli(runner, ["seen", "--backlog", "--owner-message", "message:mcp:client%3Avoice-client-99:v-bk"], state=st, log=lg)
                self.assertEqual(r_seen_bk.returncode, 0, r_seen_bk.stderr)
                rec["seen_backlog"] = (r_seen_bk.returncode, r_seen_bk.stdout)
                self.assertEqual(r_seen_bk.stdout, "Cleared 3 items.\n")

                after_bk = json.loads(st.read_text(encoding="utf-8"))
                m5 = next(it for it in after_bk["items"] if it["id"] == "m-0005")
                self.assertEqual(m5["status"], "unread", "late item omitted from backlog page must survive 'seen backlog'")

                log_text = lg.read_text(encoding="utf-8")
                self.assertNotIn("wrong-client-77", log_text)
                self.assertNotIn("What is TextFold", log_text)
                log_rows = [json.loads(l) for l in log_text.splitlines()]
                render_row = next(r for r in log_rows if r["action"] == "render" and r["outcome"] == "ok")
                save_row = next(r for r in log_rows if r["action"] == "save-shown" and r["outcome"] == "ok")
                self.assertEqual(render_row["check_in_id"], "chk-42")
                self.assertEqual(save_row["check_in_id"], "chk-42")
                self.assertEqual(render_row["item_versions"], save_row["item_versions"])
                seen_ok = [r for r in log_rows if r["action"] == "seen" and r["outcome"] == "ok"]
                self.assertTrue(all(r.get("thread") == "thread-main" and r.get("item_ids") and r.get("item_versions") for r in seen_ok))

                outputs[name] = rec
        finally:
            wal_writer.rollback()
            wal_writer.close()

        if "blood" in outputs:
            self.assertEqual(outputs["blood"], outputs["python"])

    def test_sync_fails_closed_without_default_scrub_terms_captures_delegated_backfill_and_unvisited_old_chat(self):
        add_msg(self.t3_home, "m-early-ask", "thread-new-main", "user", "2026-12-25T10:00:00Z", "Earlier ask before initial cursor?", "user")
        add_msg(self.t3_home, "m-early-ans", "thread-new-main", "assistant", "2026-12-25T10:01:00Z", "Earlier answer recovered on backfill.")
        add_msg(self.t3_home, "m-old-1", "thread-old-main", "user", "2026-12-26T06:00:00Z", "Old thread question?", "user")
        add_msg(self.t3_home, "m-old-2", "thread-old-main", "assistant", "2026-12-26T06:01:00Z", "Old thread answer arrived before thread switch.")
        add_msg(
            self.t3_home, "deleg-1", "thread-new-main", "user", "2026-12-26T06:55:00Z",
            "Delegated task finished: Audit report ready at https://shartifacts.example.invalid/view/deleg1",
            "agent",
        )
        add_msg(self.t3_home, "m-ask-1", "thread-new-main", "user", "2026-12-26T07:01:00Z", "What is on acme-work-computer?", "user")
        add_msg(
            self.t3_home, "m-ans-1", "thread-new-main", "assistant", "2026-12-26T07:02:00Z",
            "Nothing from acme-work-computer changes. Report: https://shartifacts.example.invalid/view/rep99",
        )

        st = self.tmp / "sync-state.json"
        lg = self.tmp / "sync-log.jsonl"

        empty_home = self.tmp / "empty-home"
        empty_home.mkdir()
        no_scrub_env = dict(
            os.environ,
            HOME=str(empty_home),
            UNREAD_RESULTS_STATE=str(st),
            UNREAD_RESULTS_LOG=str(lg),
            FLEET_VIEW_T3_DB=str(self.db),
            UNREAD_RESULTS_SIGN_IN=str(self.sign_in),
        )
        no_scrub_env.pop("UNREAD_RESULTS_SCRUB_TERMS", None)
        r_no_default = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-new-main", "--since", "2026-12-26T06:50:00Z"],
            capture_output=True, text=True, env=no_scrub_env, timeout=30,
        )
        self.assertEqual(r_no_default.returncode, 1, "missing both default scrub files must fail closed")

        fail_runner = self.tmp / "fail-first.py"
        fail_runner.write_text("#!/usr/bin/env python3\nimport sys\nsys.exit(1)\n", encoding="utf-8")
        fail_runner.chmod(0o755)
        env_fail = dict(
            os.environ,
            UNREAD_RESULTS_RUNNER=f"{sys.executable} {fail_runner}",
            UNREAD_RESULTS_MODEL="test-small-model",
            UNREAD_RESULTS_STATE=str(st),
            UNREAD_RESULTS_LOG=str(lg),
            UNREAD_RESULTS_SCRUB_TERMS=str(self.scrub_file),
            FLEET_VIEW_T3_DB=str(self.db),
            UNREAD_RESULTS_SIGN_IN=str(self.sign_in),
            UNREAD_RESULTS_NOW=NOW,
        )
        r_old_fail = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-old-main", "--since", "2026-12-26T05:00:00Z"],
            capture_output=True, text=True, env=env_fail, timeout=30,
        )
        self.assertEqual(r_old_fail.returncode, 1)

        prompt_capture = self.tmp / "captured_prompts.txt"
        fake_runner = self.tmp / "fake-model.py"
        fake_runner.write_text(
            f"""#!/usr/bin/env python3
import json, sys
p = sys.stdin.read()
with open({str(prompt_capture)!r}, "a", encoding="utf-8") as f:
    f.write(p + "\\n===END===\\n")
adds = []
if "SAFETY CHECK" in p:
    if "rep99" in p:
        adds.append({{"subject": "Work", "kind": "doc", "title": "Work report", "asked_message_id": "m-ask-1", "request": "What changes at work?", "result": "Nothing changes.", "links": ["https://shartifacts.example.invalid/view/rep99"], "source_message_id": "m-ans-1"}})
    if "deleg1" in p:
        adds.append({{"subject": "Audits", "kind": "doc", "title": "Delegated audit", "asked_message_id": "deleg-1", "request": "Run delegated audit", "result": "Audit report ready.", "links": ["https://shartifacts.example.invalid/view/deleg1"], "source_message_id": "deleg-1"}})
else:
    if "Old thread answer" in p:
        adds.append({{"subject": "Migration", "kind": "answer", "title": "Old thread result", "asked_message_id": "m-old-1", "request": "Old thread question?", "result": "Old thread answer arrived before thread switch.", "links": [], "source_message_id": "m-old-2"}})
    if "Earlier answer recovered" in p:
        adds.append({{"subject": "Backfill", "kind": "answer", "title": "Recovered earlier answer", "asked_message_id": "m-early-ask", "request": "Earlier ask before initial cursor?", "result": "Earlier answer recovered on backfill.", "links": [], "source_message_id": "m-early-ans"}})
print(json.dumps({{"adds": adds, "updates": [], "clears": [], "cost_usd": 0.001}}))
""",
            encoding="utf-8",
        )
        fake_runner.chmod(0o755)
        env = dict(env_fail, UNREAD_RESULTS_RUNNER=f"{sys.executable} {fake_runner}")
        done = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-new-main", "--since", "2026-12-26T06:50:00Z"],
            capture_output=True, text=True, env=env, timeout=30,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        captured = prompt_capture.read_text(encoding="utf-8")
        self.assertNotIn("acme", captured.lower())
        self.assertIn("[REDACTED_PRIVATE]", captured)
        saved = json.loads(st.read_text(encoding="utf-8"))
        titles = {it["title"] for it in saved["items"]}
        self.assertIn("Old thread result", titles, "unvisited previous Main chat whose first sync failed must still be drained")
        self.assertIn("Delegated audit", titles, "delegated task completion carrying a page link must not be dropped")
        self.assertIn("Work report", titles)

        done_bf = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-new-main", "--since", "2026-12-25T09:00:00Z"],
            capture_output=True, text=True, env=env, timeout=30,
        )
        self.assertEqual(done_bf.returncode, 0, done_bf.stderr)
        saved_bf = json.loads(st.read_text(encoding="utf-8"))
        self.assertIn("Recovered earlier answer", {it["title"] for it in saved_bf["items"]})

    def test_split_long_message_and_overlapping_sync_never_lose_parts_or_duplicate(self):
        long_part_a = "Alpha filler sentence. " * 450
        long_part_b = "Beta tail deliverable: Final audit complete."
        add_msg(
            self.t3_home, "huge-msg", "thread-split", "user", "2026-12-26T07:00:00Z",
            "Agent update:\n" + long_part_a + "\n" + long_part_a + "\n" + long_part_b,
            "agent",
        )
        st = self.tmp / "split-state.json"
        lg = self.tmp / "split-log.jsonl"
        calls_file = self.tmp / "split-calls.txt"
        runner = self.tmp / "split-model.py"
        runner.write_text(
            f"""#!/usr/bin/env python3
import json, sys, time
p = sys.stdin.read()
with open({str(calls_file)!r}, "a", encoding="utf-8") as f:
    f.write("CALL\\n")
adds = []
if "Beta tail deliverable" in p and "SAFETY CHECK" not in p:
    adds.append({{"subject": "Audits", "kind": "answer", "title": "Tail audit", "asked_message_id": "huge-msg", "request": "Final audit?", "result": "Final audit complete.", "links": [], "source_message_id": "huge-msg"}})
print(json.dumps({{"adds": adds, "updates": [], "clears": [], "cost_usd": 0.001}}))
""",
            encoding="utf-8",
        )
        runner.chmod(0o755)
        env = dict(
            os.environ,
            UNREAD_RESULTS_RUNNER=f"{sys.executable} {runner}",
            UNREAD_RESULTS_MODEL="test-small-model",
            UNREAD_RESULTS_STATE=str(st),
            UNREAD_RESULTS_LOG=str(lg),
            UNREAD_RESULTS_SCRUB_TERMS=str(self.scrub_file),
            FLEET_VIEW_T3_DB=str(self.db),
            UNREAD_RESULTS_SIGN_IN=str(self.sign_in),
            UNREAD_RESULTS_NOW=NOW,
        )
        r1 = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-split", "--since", "2026-12-26T06:50:00Z", "--max-chunks", "1"],
            capture_output=True, text=True, env=env, timeout=30,
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)
        info1 = json.loads(r1.stdout)
        self.assertGreater(info1["remaining_chunks"], 0)
        mid = json.loads(st.read_text(encoding="utf-8"))
        self.assertEqual(mid["cursors"]["thread-split"]["created_at"], "", "cursor must not advance past a partially processed message")
        self.assertTrue(mid["cursors"]["thread-split"].get("partial"))

        r2 = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-split", "--since", "2026-12-26T06:50:00Z"],
            capture_output=True, text=True, env=env, timeout=30,
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
        final = json.loads(st.read_text(encoding="utf-8"))
        self.assertEqual([it["title"] for it in final["items"]], ["Tail audit"])
        self.assertEqual(final["cursors"]["thread-split"]["created_at"], "2026-12-26T07:00:00Z")
        self.assertNotIn("partial", final["cursors"]["thread-split"])

        st_ov = self.tmp / "overlap-state.json"
        add_msg(self.t3_home, "ov-ask", "thread-ov", "user", "2026-12-26T07:00:00Z", "Overlap question?", "user")
        add_msg(self.t3_home, "ov-ans", "thread-ov", "assistant", "2026-12-26T07:01:00Z", "Overlap answer.")
        ov_calls = self.tmp / "ov-calls.txt"
        started_fifo = self.tmp / "ov-started.fifo"
        release_fifo = self.tmp / "ov-release.fifo"
        os.mkfifo(started_fifo)
        os.mkfifo(release_fifo)
        ov_runner = self.tmp / "ov-model.py"
        ov_runner.write_text(
            f"""#!/usr/bin/env python3
import json, sys
sys.stdin.read()
with open({str(started_fifo)!r}, "w", encoding="utf-8") as f:
    f.write("ready\\n")
with open({str(release_fifo)!r}, "r", encoding="utf-8") as f:
    f.read()
with open({str(ov_calls)!r}, "a", encoding="utf-8") as f:
    f.write("1\\n")
print(json.dumps({{"adds": [{{"subject": "Overlap", "kind": "answer", "title": "Overlap answer", "asked_message_id": "ov-ask", "request": "Overlap question?", "result": "Overlap answer.", "links": [], "source_message_id": "ov-ans"}}], "updates": [], "clears": [], "cost_usd": 0.001}}))
""",
            encoding="utf-8",
        )
        ov_runner.chmod(0o755)
        env_ov = dict(env, UNREAD_RESULTS_RUNNER=f"{sys.executable} {ov_runner}", UNREAD_RESULTS_STATE=str(st_ov))
        results: list[subprocess.CompletedProcess[str]] = []

        def run_one():
            results.append(subprocess.run(
                [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-ov", "--since", "2026-12-26T06:50:00Z"],
                capture_output=True, text=True, env=env_ov, timeout=30,
            ))

        t1 = threading.Thread(target=run_one)
        t2 = threading.Thread(target=run_one)
        t1.start()
        with open(started_fifo, "r", encoding="utf-8") as f:
            self.assertEqual(f.read().strip(), "ready")
        t2.start()
        with open(release_fifo, "w", encoding="utf-8") as f:
            f.write("go\\n")
        t1.join()
        t2.join()
        self.assertEqual([r.returncode for r in results], [0, 0])
        self.assertEqual(len(ov_calls.read_text(encoding="utf-8").splitlines()), 1, "overlapping sync must serialize and call model only once")
        ov_store = json.loads(st_ov.read_text(encoding="utf-8"))
        self.assertEqual(len(ov_store["items"]), 1, "overlapping sync must never duplicate unlinked answers")

    def test_flushed_chat_bundle_is_captured_even_when_model_skips_it(self):
        filler = "Routine progress line for another module. " * 260
        long_bundle = (
            "Earlier update (2026-12-26T07:05:00Z). Later corrections take precedence. Agent update from lead:\n"
            + filler
            + "\n\nEarlier update (2026-12-26T07:06:00Z). Later corrections take precedence. Agent update from lead:\n"
            + "Backup failed. The certificate expires on Friday. 1 of 3."
        )
        self.assertGreater(len(long_bundle), 10000)
        add_msg(self.t3_home, "flush-1", "thread-flush", "user", "2026-12-26T07:10:00Z", long_bundle, "agent")
        st = self.tmp / "flush-state.json"
        empty_runner = self.tmp / "empty-model.py"
        empty_runner.write_text('#!/usr/bin/env python3\nimport json, sys\nsys.stdin.read()\nprint(json.dumps({"adds": [], "updates": [], "clears": [], "cost_usd": 0.001}))\n', encoding="utf-8")
        empty_runner.chmod(0o755)
        env = dict(
            os.environ,
            UNREAD_RESULTS_RUNNER=f"{sys.executable} {empty_runner}",
            UNREAD_RESULTS_MODEL="test-small-model",
            UNREAD_RESULTS_STATE=str(st),
            UNREAD_RESULTS_LOG=str(self.tmp / "flush-log.jsonl"),
            UNREAD_RESULTS_SCRUB_TERMS=str(self.scrub_file),
            FLEET_VIEW_T3_DB=str(self.db),
            UNREAD_RESULTS_SIGN_IN=str(self.sign_in),
            UNREAD_RESULTS_NOW=NOW,
        )
        r = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-flush", "--since", "2026-12-26T06:50:00Z"],
            capture_output=True, text=True, env=env, timeout=30,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        saved = json.loads(st.read_text(encoding="utf-8"))
        results = [it["result"] for it in saved["items"]]
        self.assertIn("Backup failed.", results)
        self.assertIn("The certificate expires on Friday.", results)
        self.assertIn("1 of 3.", results)
        backup_id = next(it["id"] for it in saved["items"] if it["result"] == "Backup failed.")
        cert_id = next(it["id"] for it in saved["items"] if it["result"] == "The certificate expires on Friday.")
        self.assertNotEqual(backup_id, cert_id, "separate matters in one missed notice must get separate entries")
        UR.apply_ops(
            saved,
            {"adds": [], "updates": [{"id": backup_id, "result": "Backup works again.", "updated_at": "2026-12-26T07:20:00Z"}], "clears": []},
            self.db, self.sign_in,
        )
        self.assertEqual(
            next(it["result"] for it in saved["items"] if it["id"] == cert_id),
            "The certificate expires on Friday.",
            "updating one missed matter must never wipe out an unrelated matter",
        )

    def test_sync_discovers_unvisited_main_chat_persists_backfill_and_rejects_negated_clears(self):
        con = sqlite3.connect(str(self.db))
        con.execute(
            "CREATE TABLE IF NOT EXISTS orchestration_v2_projection_threads ("
            "thread_id TEXT PRIMARY KEY, project_id TEXT, title TEXT, updated_at TEXT, deleted_at TEXT)"
        )
        con.execute(
            "INSERT OR REPLACE INTO orchestration_v2_projection_threads VALUES (?,?,?,?,NULL)",
            ("thread-brand-new-main", "proj-main", "Main", "2026-12-26T08:00:00Z"),
        )
        con.execute(
            "INSERT OR REPLACE INTO orchestration_v2_projection_threads VALUES (?,?,?,?,NULL)",
            ("thread-never-synced-main", "proj-main", "Main", "2026-12-26T07:30:00Z"),
        )
        con.execute(
            "INSERT OR REPLACE INTO orchestration_v2_projection_threads VALUES (?,?,?,?,NULL)",
            ("thread-lead-ignore", "proj-main", "Lead work", "2026-12-26T07:30:00Z"),
        )
        con.commit()
        con.close()

        add_msg(self.t3_home, "ns-ask", "thread-never-synced-main", "user", "2026-12-26T07:20:00Z", "Unvisited chat question?", "user")
        add_msg(self.t3_home, "ns-ans", "thread-never-synced-main", "assistant", "2026-12-26T07:21:00Z", "Unvisited chat answer.")
        add_msg(self.t3_home, "lead-m", "thread-lead-ignore", "assistant", "2026-12-26T07:22:00Z", "Lead thread noise.")

        pad = "Padding sentence for batch splitting. " * 450
        add_msg(self.t3_home, "bf-1", "thread-brand-new-main", "assistant", "2026-12-20T10:00:00Z", "Backfill batch one. " + pad)
        add_msg(self.t3_home, "bf-2", "thread-brand-new-main", "assistant", "2026-12-21T10:00:00Z", "Backfill batch two. " + pad)
        add_msg(self.t3_home, "cur-1", "thread-brand-new-main", "user", "2026-12-26T07:40:00Z", "I haven't seen the Homelab plan yet. Seen Blood, keep Homelab.", "user")

        st = self.tmp / "disc-state.json"
        calls_file = self.tmp / "disc-calls.txt"
        runner = self.tmp / "disc-model.py"
        runner.write_text(
            f"""#!/usr/bin/env python3
import json, sys
p = sys.stdin.read()
with open({str(calls_file)!r}, "a", encoding="utf-8") as f:
    if "Backfill batch one" in p: f.write("BF1\\n")
    elif "Backfill batch two" in p: f.write("BF2\\n")
    else: f.write("OTHER\\n")
adds, clears = [], []
if "Unvisited chat answer" in p and "SAFETY CHECK" not in p:
    adds.append({{"subject": "Homelab", "kind": "answer", "title": "Homelab plan", "asked_message_id": "ns-ask", "request": "Unvisited chat question?", "result": "Unvisited chat answer.", "links": [], "source_message_id": "ns-ans"}})
if "Backfill batch one" in p and "SAFETY CHECK" not in p:
    adds.append({{"subject": "Backfill", "kind": "answer", "title": "BF One", "asked_message_id": "bf-1", "request": "Q1", "result": "A1.", "links": [], "source_message_id": "bf-1"}})
if "Backfill batch two" in p and "SAFETY CHECK" not in p:
    adds.append({{"subject": "Backfill", "kind": "answer", "title": "BF Two", "asked_message_id": "bf-2", "request": "Q2", "result": "A2.", "links": [], "source_message_id": "bf-2"}})
if "I haven't seen the Homelab plan" in p:
    clears.append({{"id": "m-0001", "seen_message_id": "cur-1"}})
print(json.dumps({{"adds": adds, "updates": [], "clears": clears, "cost_usd": 0.001}}))
""",
            encoding="utf-8",
        )
        runner.chmod(0o755)
        env = dict(
            os.environ,
            UNREAD_RESULTS_RUNNER=f"{sys.executable} {runner}",
            UNREAD_RESULTS_MODEL="test-small-model",
            UNREAD_RESULTS_STATE=str(st),
            UNREAD_RESULTS_LOG=str(self.tmp / "disc-log.jsonl"),
            UNREAD_RESULTS_SCRUB_TERMS=str(self.scrub_file),
            FLEET_VIEW_T3_DB=str(self.db),
            UNREAD_RESULTS_SIGN_IN=str(self.sign_in),
            UNREAD_RESULTS_NOW=NOW,
        )
        r0 = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-brand-new-main", "--since", "2026-12-26T07:00:00Z"],
            capture_output=True, text=True, env=env, timeout=30,
        )
        self.assertEqual(r0.returncode, 0, r0.stderr)
        s0 = json.loads(st.read_text(encoding="utf-8"))
        self.assertEqual(len(s0["items"]), 1)
        self.assertEqual(s0["items"][0]["title"], "Homelab plan")
        self.assertEqual(s0["items"][0]["status"], "unread", "negated/kept message must never clear Homelab in sync")

        r1 = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-brand-new-main", "--since", "2026-12-20T00:00:00Z", "--max-chunks", "1"],
            capture_output=True, text=True, env=env, timeout=30,
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)
        info1 = json.loads(r1.stdout)
        self.assertEqual(info1["remaining_chunks"], 1)
        s1 = json.loads(st.read_text(encoding="utf-8"))
        self.assertTrue(s1["cursors"]["thread-brand-new-main"].get("backfill"), "backfill progress must persist after chunk 1")

        r2 = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-brand-new-main", "--since", "2026-12-20T00:00:00Z", "--max-chunks", "1"],
            capture_output=True, text=True, env=env, timeout=30,
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
        info2 = json.loads(r2.stdout)
        self.assertEqual(info2["remaining_chunks"], 0)
        calls = calls_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(calls.count("BF1"), 1, "backfill rerun must not re-process already-saved batch 1")
        self.assertEqual(calls.count("BF2"), 1)
        s2 = json.loads(st.read_text(encoding="utf-8"))
        self.assertEqual(s2["cursors"]["thread-brand-new-main"]["oldest_read_at"], "2026-12-20T00:00:00Z")
        self.assertNotIn("backfill", s2["cursors"]["thread-brand-new-main"])

    def test_failed_save_newer_delivered_list_refuses_stale_seen_all_in_both_runners(self):
        add_msg(
            self.t3_home, "main-stale-1", "thread-stale", "assistant", "2026-12-26T08:03:00Z",
            "1. Fresh post-backlog item — Fresh answer.\n2. Homelab plan — https://shartifacts.example.invalid/a/plan2",
        )
        add_msg(
            self.t3_home, "main-stale-2", "thread-stale", "assistant", "2026-12-26T08:04:00Z",
            "1. Fresh post-backlog item\n2. Homelab plan\n3. Dell test speed — 286s vs 126s on GitHub.",
        )
        add_msg(self.t3_home, "owner-stale-all", "thread-stale", "user", "2026-12-26T08:05:00Z", "seen all", "user")
        for name, runner in self.runners():
            st = self.tmp / f"stale-{name}.json"
            lg = self.tmp / f"stale-{name}.jsonl"
            self._seed_store(st)
            r_ren = self.run_cli(runner, ["render", "--thread", "thread-stale", "--since", "2026-12-25T08:30:00Z", "--save-shown"], state=st, log=lg)
            self.assertEqual(r_ren.returncode, 0, r_ren.stderr)
            r_seen = self.run_cli(runner, ["seen", "all", "--thread", "thread-stale", "--owner-message", "owner-stale-all"], state=st, log=lg)
            self.assertEqual(r_seen.returncode, 2, f"{name}: must refuse seen all when a newer delivered list was not saved")

    def test_sync_atomic_pass1_pass2_rollback_on_pass2_failure(self):
        add_msg(self.t3_home, "a1-ask", "thread-atomic", "user", "2026-12-26T07:00:00Z", "Ask?", "user")
        add_msg(
            self.t3_home, "a1-ans", "thread-atomic", "assistant", "2026-12-26T07:01:00Z",
            "Answer with link https://shartifacts.example.invalid/view/missed1",
        )
        st = self.tmp / "atomic-state.json"
        runner = self.tmp / "atomic-model.py"
        runner.write_text(
            """#!/usr/bin/env python3
import json, sys
p = sys.stdin.read()
if "SAFETY CHECK" in p:
    sys.stderr.write("pass 2 failed\\n")
    sys.exit(1)
print(json.dumps({"adds": [{"subject": "Atomic", "kind": "answer", "title": "Pass 1 item", "asked_message_id": "a1-ask", "request": "Ask?", "result": "Partial pass 1.", "links": [], "source_message_id": "a1-ans"}], "updates": [], "clears": [], "cost_usd": 0.001}))
""",
            encoding="utf-8",
        )
        runner.chmod(0o755)
        env = dict(
            os.environ,
            UNREAD_RESULTS_RUNNER=f"{sys.executable} {runner}",
            UNREAD_RESULTS_MODEL="test-small-model",
            UNREAD_RESULTS_STATE=str(st),
            UNREAD_RESULTS_LOG=str(self.tmp / "atomic-log.jsonl"),
            UNREAD_RESULTS_SCRUB_TERMS=str(self.scrub_file),
            FLEET_VIEW_T3_DB=str(self.db),
            UNREAD_RESULTS_SIGN_IN=str(self.sign_in),
            UNREAD_RESULTS_NOW=NOW,
        )
        r = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-atomic", "--since", "2026-12-26T06:50:00Z"],
            capture_output=True, text=True, env=env, timeout=30,
        )
        self.assertEqual(r.returncode, 1)
        saved = json.loads(st.read_text(encoding="utf-8"))
        self.assertEqual(saved["items"], [], "pass-2 failure must not leave half-committed pass-1 items on disk")


if __name__ == "__main__":
    unittest.main()
