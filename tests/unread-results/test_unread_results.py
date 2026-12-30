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
sys.path.insert(0, str(REPO / "tests/blood"))
from blood_toolchain import compiler  # noqa: E402

PY_SCRIPT = REPO / "dot_local/share/agent-harness/workflow_clients/unread_results.py"
NOW = "2026-12-26T08:02:00Z"
MSG_TABLE = "orchestration_v2_projection_messages"
THREAD_TABLE = "orchestration_v2_projection_threads"


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


UR = load_module("unread_results_mod", PY_SCRIPT)


def add_msg(t3_home: Path, mid: str, tid: str, role: str, created_at: str, text: str, created_by: str | None = None, streaming: bool | None = None) -> None:
    payload: dict[str, object] = {"text": text}
    if created_by is not None:
        payload["createdBy"] = created_by
    if streaming is not None:
        payload["streaming"] = streaming
    t3_store.add(
        t3_home,
        MSG_TABLE,
        message_id=mid,
        thread_id=tid,
        role=role,
        created_at=created_at,
        payload_json=json.dumps(payload),
    )


def add_thread(t3_home: Path, tid: str, project_id: str, title: str, updated_at: str) -> None:
    t3_store.add(
        t3_home,
        THREAD_TABLE,
        thread_id=tid,
        project_id=project_id,
        title=title,
        updated_at=updated_at,
        deleted_at=None,
    )


class PureDomainTests(unittest.TestCase):
    def test_background_never_assigned_to_multiple_answers_or_a_pending_question(self):
        source = {"id": "source", "at": NOW, "speaker": "MAIN", "text": "Background: Pump failed.\nPump replaced. Valve inspected."}
        for answers in (["Pump replaced.", "Valve inspected."], ["Waiting — no answer yet."]):
            ops = [{"source_message_id": "source", "result": answer} for answer in answers]
            added = UR.normalize_chunk_ops({"adds": ops}, {"source": source}, {}, [source])["adds"]
            self.assertEqual([op["result"] for op in added], answers)
            self.assertFalse(any(op.get("background") for op in added))

    def test_background_survives_a_correction_and_a_saved_notice(self):
        note = "Background: Two tests stopped. The cause is unknown."
        store = UR.empty_store()
        with tempfile.TemporaryDirectory() as directory:
            db, sign_in = Path(directory) / "none.sqlite", Path(directory) / "si"
            UR.apply_ops(store, {"adds": [{"request": "What happened?", "result": "First answer.",
                                           "background": note, "source_message_id": "first"}]}, db, sign_in)
            item = store["items"][0]
            UR.apply_ops(store, {"updates": [{"id": item["id"], "result": "Correction.",
                                               "source_message_id": "second"}]}, db, sign_in)
            self.assertEqual(UR.display_result(item), note + " Correction.")
            notices = Path(directory) / "notes.json"
            notices.write_text(json.dumps([{"id": "notice", "text": note + "\nThey stopped again."}]))
            UR.ingest_saved_notices_deterministic(store, notices, extra_terms=[])
            notice = store["items"][-1]
            self.assertEqual(notice["background"], note)
            self.assertEqual(UR.display_result(notice), note + " They stopped again.")

    def test_newer_background_replaces_old_on_update_and_replay(self):
        old_bg = "Background: Two tests stopped. The cause is unknown."
        new_bg = "Background: Root cause found in valve. Valve replaced."
        replayed_bg = "Background: Replayed with updated diagnosis."
        store = UR.empty_store()
        with tempfile.TemporaryDirectory() as directory:
            db, sign_in = Path(directory) / "none.sqlite", Path(directory) / "si"
            UR.apply_ops(
                store,
                {
                    "adds": [
                        {
                            "request": "What happened?",
                            "result": "First answer.",
                            "background": old_bg,
                            "source_message_id": "first",
                            "asked_at": "2026-12-28T10:00:00Z",
                            "updated_at": "2026-12-28T10:00:00Z",
                        }
                    ]
                },
                db,
                sign_in,
            )
            item = store["items"][0]
            # Mark seen, then deliver a newer result with its own background
            item["status"] = "seen"
            item["seen_at"] = "2026-12-28T11:00:00Z"
            item["seen_version_at"] = "2026-12-28T11:00:00Z"
            UR.apply_ops(
                store,
                {
                    "updates": [
                        {
                            "id": item["id"],
                            "result": "Valve fixed.",
                            "background": new_bg,
                            "source_message_id": "second",
                            "updated_at": "2026-12-28T12:00:00Z",
                        }
                    ]
                },
                db,
                sign_in,
            )
            self.assertEqual(item["background"], new_bg)
            self.assertEqual(UR.display_result(item), new_bg + " Valve fixed.")
            self.assertNotIn(old_bg, UR.display_result(item))

            # Replayed add with same source_message_id/request/result and newer background
            UR.apply_ops(
                store,
                {
                    "adds": [
                        {
                            "request": "What happened?",
                            "result": "Valve fixed.",
                            "background": replayed_bg,
                            "source_message_id": "second",
                            "asked_at": "2026-12-28T12:00:00Z",
                            "updated_at": "2026-12-28T12:30:00Z",
                        }
                    ]
                },
                db,
                sign_in,
            )
            self.assertEqual(item["background"], replayed_bg)
            self.assertEqual(UR.display_result(item), replayed_bg + " Valve fixed.")

    def test_result_keeps_its_authors_background(self):
        note = "On 2 Dec the pump stopped. Two restarts failed. The cause is unknown."
        source = {"id": "source", "at": NOW, "speaker": "MAIN", "text": "Background: " + note + "\nPump replaced."}
        for kind in ("adds", "updates"):
            op = {"source_message_id": "source", "result": "Pump replaced."}
            def result():
                return UR.display_result(UR.normalize_chunk_ops({kind: [op]}, {"source": source}, {}, [source])[kind][0])
            self.assertEqual(result(), "Background: " + note + " Pump replaced.")
            op["result"] = result()
            self.assertEqual(result().count(note), 1)
            op["result"] = "Pump replaced."
            source["speaker"] = "OWNER"
            self.assertEqual(result(), "Pump replaced.")
            source["speaker"] = "MAIN"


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
        self.assertIn("1. [m-0003] Codex pace — Will Codex last?", text)
        self.assertIn("## Older unread reports, pages and files", text)
        self.assertIn("2. [m-0001] AlphaSignal review — Not worth it; 0 of 10 saved posts. https://shartifacts.example.invalid/view/a1", text)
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

    def test_split_flushed_bundle_with_mcp_colons_and_multi_statement_preservation(self):
        bundle = (
            "Earlier update (2026-12-26T07:05:00+00:00). Later corrections take precedence. Agent update from mcp:launch:lead-a:\n"
            "Backup audit ready. Restore failed. Backup failed.\n\n"
            "Earlier update (2026-12-26T07:06:00+00:00). Later corrections take precedence. Agent update from mcp:launch:lead-b:\n"
            "Waiting for a replacement disk before backups can run."
        )
        blocks = UR.split_flushed_bundle(bundle)
        self.assertEqual(len(blocks), 2)
        self.assertEqual(blocks[0], (1, "2026-12-26T07:05:00Z", "mcp:launch:lead-a", "Backup audit ready. Restore failed. Backup failed."))
        self.assertEqual(blocks[1], (2, "2026-12-26T07:06:00Z", "mcp:launch:lead-b", "Waiting for a replacement disk before backups can run."))

        store = UR.empty_store()
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "x.sqlite"
            si = Path(td) / "si"
            UR._append_verbatim_notice_item(
                store, "notice:n1", "2026-12-26T07:00:00Z", "lead",
                "Backup audit ready. Restore failed.",
                "2026-12-26T07:00:00Z",
            )
            UR.apply_ops(store, {
                "adds": [
                    {
                        "subject": "Ops", "kind": "answer", "title": "Backup works",
                        "asked_message_id": "agent-msg-1", "source_message_id": "agent-msg-1",
                        "request": "Agent update", "result": "Backup works again.",
                        "asked_at": "2026-12-26T07:10:00Z", "updated_at": "2026-12-26T07:10:00Z",
                    },
                    {
                        "subject": "Ops", "kind": "answer", "title": "Cert expired",
                        "asked_message_id": "agent-msg-1", "source_message_id": "agent-msg-1",
                        "request": "Agent update", "result": "Certificate expired.",
                        "asked_at": "2026-12-26T07:10:00Z", "updated_at": "2026-12-26T07:10:00Z",
                    },
                ],
                "updates": [
                    {
                        "id": "m-0001",
                        "result": "Backup audit ready. Restore failed.",
                        "source_message_id": "main-reply-0",
                        "updated_at": "2026-12-26T07:05:00Z",
                    },
                    {
                        "id": "m-0001",
                        "result": "Backup failed.",
                        "source_message_id": "agent-msg-2",
                        "updated_at": "2026-12-26T07:20:00Z",
                    },
                    {
                        "id": "m-0001",
                        "result": "Certificate expired.",
                        "source_message_id": "agent-msg-2",
                        "updated_at": "2026-12-26T07:20:00Z",
                    },
                ],
            }, db, si)
            self.assertEqual(len(store["items"]), 5, "two adds sharing message and request must both stay, and two updates to a verbatim entry must both become new entries")
            self.assertEqual(store["items"][0]["result"], "Backup audit ready. Restore failed.")
            self.assertEqual(store["items"][1]["result"], "Backup failed.")
            self.assertEqual(store["items"][2]["result"], "Certificate expired.")
            self.assertEqual(store["items"][3]["result"], "Backup works again.")
            self.assertEqual(store["items"][4]["result"], "Certificate expired.")
            UR.apply_ops(store, {
                "adds": [],
                "updates": [
                    {
                        "id": "m-0004",
                        "result": "Disk still full.",
                        "source_message_id": "agent-msg-1",
                        "updated_at": "2026-12-26T07:10:00Z",
                    },
                    {
                        "id": "m-0004",
                        "result": "Backup works again.",
                        "links": ["https://shartifacts.example.invalid/view/aud1"],
                        "source_message_id": "agent-msg-1",
                        "updated_at": "2026-12-26T07:10:00Z",
                    },
                ],
            }, db, si)
            self.assertEqual(store["items"][3]["result"], "Backup works again. Disk still full.", "same-message update already contained in unread item must keep full text while adding links")
            self.assertEqual(store["items"][3]["links"], ["https://shartifacts.example.invalid/view/aud1"])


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
        blood = compiler()
        if blood:
            bdir = Path(tempfile.mkdtemp(prefix="ur-blood-bin-"))
            cls.addClassCleanup(shutil.rmtree, bdir, True)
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
        add_msg(self.t3_home, "owner-typed-all", "thread-main", "user", "2026-12-26T08:05:00Z", "seen all", "user")
        add_msg(self.t3_home, "owner-typed-1", "thread-main", "user", "2026-12-26T08:05:30Z", "seen 1", "user")
        add_msg(
            self.t3_home, "owner-all-but-pages", "thread-main", "user", "2026-12-26T08:05:50Z",
            "9 yes 10 i'd like everything to remain until explicitly acked from me. ack the new since last catch up. ack in progress. ack seen, all but the pages.",
            "user",
        )
        add_msg(self.t3_home, "owner-except-2", "thread-main", "user", "2026-12-26T08:05:52Z", "seen all except 2", "user")
        add_msg(self.t3_home, "owner-old-predate", "thread-main", "user", "2026-12-26T07:00:00Z", "seen 1", "user")
        add_msg(self.t3_home, "owner-other-thread", "thread-other", "user", "2026-12-26T08:05:00Z", "seen 1", "user")
        add_msg(self.t3_home, "message:mcp:client%3Avoice-client-99:v-all", "thread-main", "user", "2026-12-26T08:06:00Z", "seen all", "agent")
        add_msg(self.t3_home, "message:mcp:client%3Avoice-client-99:v-hl", "thread-main", "user", "2026-12-26T08:06:30Z", "seen Homelab", "agent")
        add_msg(self.t3_home, "owner-after-empty", "thread-main", "user", "2026-12-26T08:07:45Z", "seen all", "user")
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
                self.assertIn("1. [m-0004] Fresh post-backlog item", r_render.stdout)
                self.assertIn("2. [m-0002] Homelab plan —", r_render.stdout)
                self.assertIn("… https://shartifacts.example.invalid/a/plan2", r_render.stdout)
                self.assertIn('- TextFold, 1 unread, oldest 25 December; say "show TextFold"', r_render.stdout)

                r_save = self.run_cli(runner, ["save-shown", "--snapshot", str(snap), "--check-in-id", "chk-42"], state=st, log=lg)
                self.assertEqual(r_save.returncode, 0, r_save.stderr)
                self.assertEqual(stat.S_IMODE(st.stat().st_mode), 0o600)

                self.assertEqual(self.run_cli(runner, ["seen", "1", "--owner-message", "agent-msg-1"], state=st, log=lg).returncode, 2)
                self.assertEqual(self.run_cli(runner, ["seen", "1", "--owner-message", "owner-other-thread"], state=st, log=lg).returncode, 2)
                self.assertEqual(self.run_cli(runner, ["seen", "1", "--owner-message", "owner-old-predate"], state=st, log=lg).returncode, 2)
                r_bad_sign = self.run_cli(runner, ["seen", "1", "--owner-message", "message:mcp:client%3Awrong-client-77:bad"], state=st, log=lg)
                self.assertEqual(r_bad_sign.returncode, 2)
                self.assertNotIn("wrong-client-77", r_bad_sign.stderr)

                r_ex2 = self.run_cli(runner, ["seen", "all", "--except", "2", "--owner-message", "owner-except-2"], state=st, log=lg)
                self.assertEqual(r_ex2.returncode, 0, r_ex2.stderr)
                self.assertEqual(r_ex2.stdout, "Cleared 1 item: Fresh post-backlog item.\n")
                self.assertEqual(self.run_cli(runner, ["unseen", "m-0004"], state=st, log=lg).returncode, 0)

                r_ex_pages = self.run_cli(runner, ["seen", "all", "--except-pages", "--owner-message", "owner-all-but-pages"], state=st, log=lg)
                self.assertEqual(r_ex_pages.returncode, 0, r_ex_pages.stderr)
                rec["seen_except_pages"] = (r_ex_pages.returncode, r_ex_pages.stdout)
                self.assertEqual(r_ex_pages.stdout, "Cleared 1 item: Fresh post-backlog item.\n")
                self.assertEqual(self.run_cli(runner, ["unseen", "m-0004"], state=st, log=lg).returncode, 0)

                r_inspect = self.run_cli(runner, ["show", "Homelab"], state=st, log=lg, now="2026-12-26T08:05:35Z")
                self.assertEqual(r_inspect.returncode, 0, r_inspect.stderr)
                self.assertIn("[m-0003] Dell test speed", r_inspect.stdout, "show must print item ids for seen --id")
                r_by_id = self.run_cli(runner, ["seen", "--id", "m-0003", "--owner-message", "owner-typed-1"], state=st, log=lg)
                self.assertEqual(r_by_id.returncode, 0, r_by_id.stderr)
                self.assertEqual(r_by_id.stdout, "Cleared 1 item: Dell test speed.\n")
                self.assertEqual(self.run_cli(runner, ["unseen", "m-0003"], state=st, log=lg).returncode, 0)

                r_seen1 = self.run_cli(runner, ["seen", "1", "--owner-message", "owner-typed-1"], state=st, log=lg)
                self.assertEqual(r_seen1.returncode, 0, r_seen1.stderr)
                rec["seen1"] = (r_seen1.returncode, r_seen1.stdout)
                after_seen1 = json.loads(st.read_text(encoding="utf-8"))
                self.assertEqual(next(it["status"] for it in after_seen1["items"] if it["id"] == "m-0004"), "seen")

                r_newer_show = self.run_cli(runner, ["show", "Homelab", "--save-shown"], state=st, log=lg, now="2026-12-26T08:05:40Z")
                self.assertEqual(r_newer_show.returncode, 0, r_newer_show.stderr)
                r_predate_newer = self.run_cli(runner, ["seen", "1", "--owner-message", "owner-typed-1"], state=st, log=lg)
                self.assertEqual(r_predate_newer.returncode, 2, "seen 1 with a message older than the newest saved list must fail closed instead of clearing an older list")

                r_show = self.run_cli(runner, ["show", "TextFold", "--save-shown"], state=st, log=lg, now="2026-12-26T08:05:57Z")
                self.assertEqual(r_show.returncode, 0, r_show.stderr)
                rec["show"] = (r_show.returncode, r_show.stdout)
                self.assertIn("1. [m-0001] What is TextFold", r_show.stdout)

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

                r_seen_bk = self.run_cli(runner, ["seen", "--backlog", "--owner-message", "message:mcp:client%3Avoice-client-99:v-bk"], state=st, log=lg)
                self.assertEqual(r_seen_bk.returncode, 0, r_seen_bk.stderr)
                rec["seen_backlog"] = (r_seen_bk.returncode, r_seen_bk.stdout)
                self.assertEqual(r_seen_bk.stdout, "Cleared 3 items: What is TextFold, Homelab plan, Dell test speed.\n")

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

    def test_flushed_chat_bundle_and_waiting_notices_ingest_verbatim_without_model_or_duplicates(self):
        filler = "Routine progress line for another module. " * 260
        shared_prefix = "Service status report for production cluster storage node alpha-storage-primary-01: "
        long_bundle = (
            "Earlier update (2026-12-26T07:05:00+00:00). Later corrections take precedence. Agent update from mcp:launch:lead-1:\n"
            + filler
            + "\n\nEarlier update (2026-12-26T07:06:00+00:00). Later corrections take precedence. Agent update from mcp:launch:lead-2:\n"
            + shared_prefix + "backup failed on volume A."
            + "\n\nEarlier update (2026-12-26T07:07:00+00:00). Later corrections take precedence. Agent update from mcp:launch:lead-3:\n"
            + shared_prefix + "certificate expires on Friday."
        )
        self.assertGreater(len(long_bundle), 10000)
        add_msg(
            self.t3_home, "message:mcp:client%3At3-cli-client-88:flush-1", "thread-flush", "user",
            "2026-12-26T07:10:00Z", long_bundle, "agent",
        )
        notices_file = self.tmp / "waiting-flush.json"
        notices_file.write_text(json.dumps([
            {
                "id": "n-dup",
                "at": 1798268760,
                "sender": "mcp:launch:lead-2",
                "text": shared_prefix + "backup failed on volume A.",
                "routine": True,
                "chat_delivered": True,
            },
            {
                "id": "n-only",
                "at": 1798268880,
                "sender": "mcp:launch:lead-4",
                "text": "Roof audit ready on AcmeCorp: https://shartifacts.example.invalid/view/r1. Backup failed.",
                "routine": True,
            },
            {
                "id": "n-same-a",
                "at": 1798268900,
                "sender": "mcp:launch:job-a",
                "text": "Backup failed.",
                "routine": True,
            },
            {
                "id": "n-same-b",
                "at": 1798268960,
                "sender": "mcp:launch:job-b",
                "text": "Backup failed.",
                "routine": True,
            },
            {
                "id": "n-corr-part",
                "at": 1798269000,
                "sender": "mcp:launch:lead-4",
                "text": "Roof audit v2 ready: https://shartifacts.example.invalid/view/r2.\nCorrection. Original: Roof audit ready on AcmeCorp: https://shartifacts.example.invalid/view/r1.",
                "routine": True,
            },
        ]), encoding="utf-8")
        st = self.tmp / "flush-state.json"
        fail_if_called = self.tmp / "fail-model.py"
        fail_if_called.write_text('#!/usr/bin/env python3\nimport sys\nsys.stderr.write("model must not be called\\n")\nsys.exit(9)\n', encoding="utf-8")
        fail_if_called.chmod(0o755)
        env = dict(
            os.environ,
            UNREAD_RESULTS_RUNNER=f"{sys.executable} {fail_if_called}",
            UNREAD_RESULTS_MODEL="test-small-model",
            UNREAD_RESULTS_STATE=str(st),
            UNREAD_RESULTS_LOG=str(self.tmp / "flush-log.jsonl"),
            UNREAD_RESULTS_SCRUB_TERMS=str(self.scrub_file),
            FLEET_VIEW_T3_DB=str(self.db),
            UNREAD_RESULTS_SIGN_IN=str(self.sign_in),
            UNREAD_RESULTS_NOW=NOW,
        )
        # 1. --notices-only ingests waiting notices with ZERO model calls (fail-model.py must not be called)
        r_no = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-flush", "--notices-only", "--notices-file", str(notices_file)],
            capture_output=True, text=True, env=env, timeout=30,
        )
        self.assertEqual(r_no.returncode, 0, r_no.stderr)
        info_no = json.loads(r_no.stdout)
        self.assertEqual(info_no["cost_usd"], 0.0)
        self.assertEqual(info_no["chunks"], 0)
        self.assertEqual(sorted(info_no["ingested_notice_ids"]), ["n-corr-part", "n-dup", "n-only", "n-same-a", "n-same-b"])
        self.assertGreater(info_no["pending_classify"], 0)

        # 2. Full sync ingests flushed bundles verbatim and runs the existing classification pass without rewriting verbatim text
        cls_runner = self.tmp / "cls-model.py"
        cls_runner.write_text(
            '#!/usr/bin/env python3\nimport json, re, sys\n'
            'prompt = sys.stdin.read()\n'
            'ids = re.findall(r"\\[CLASSIFY NOTICE (m-\\d+)\\]", prompt)\n'
            'out = {"adds": [], "updates": [{"id": i, "kind": "news", "open_work": False} for i in ids]}\n'
            'print(json.dumps({"result": json.dumps(out), "total_cost_usd": 0.0}))\n',
            encoding="utf-8",
        )
        cls_runner.chmod(0o755)
        env_cls = dict(env, UNREAD_RESULTS_RUNNER=f"{sys.executable} {cls_runner}")
        st = self.tmp / "flush-state-full.json"
        env_cls["UNREAD_RESULTS_STATE"] = str(st)
        r = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-flush", "--since", "2026-12-26T06:50:00Z", "--notices-file", str(notices_file)],
            capture_output=True, text=True, env=env_cls, timeout=30,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        info = json.loads(r.stdout)
        self.assertEqual(sorted(info["ingested_notice_ids"]), ["n-corr-part", "n-dup", "n-only", "n-same-a", "n-same-b"])
        raw_store_text = st.read_text(encoding="utf-8")
        self.assertNotIn("t3-cli-client-88", raw_store_text, "sign-in client ID must be scrubbed from flushed bundles")
        self.assertNotIn("AcmeCorp", raw_store_text, "private terms must be scrubbed before storing saved notices")
        saved = json.loads(raw_store_text)
        self.assertEqual(len(saved["items"]), 7, "each waiting notice including a queued correction stays its own verbatim entry so nothing in an earlier notice is overwritten")
        joined = "\n".join(it["result"] for it in saved["items"])
        self.assertIn("backup failed on volume A.", joined)
        self.assertIn("certificate expires on Friday.", joined)
        self.assertIn("Roof audit ready on [REDACTED_PRIVATE]: https://shartifacts.example.invalid/view/r1. Backup failed.", joined)
        self.assertIn("Roof audit v2 ready: https://shartifacts.example.invalid/view/r2.", joined)

        st_rev = self.tmp / "flush-state-rev.json"
        env_rev = dict(env_cls, UNREAD_RESULTS_STATE=str(st_rev))
        r_rev1 = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-flush", "--since", "2026-12-26T06:50:00Z"],
            capture_output=True, text=True, env=env_rev, timeout=30,
        )
        self.assertEqual(r_rev1.returncode, 0, r_rev1.stderr)
        r_rev2 = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-flush", "--since", "2026-12-26T06:50:00Z", "--notices-file", str(notices_file)],
            capture_output=True, text=True, env=env_rev, timeout=30,
        )
        self.assertEqual(r_rev2.returncode, 0, r_rev2.stderr)
        self.assertEqual(sorted(json.loads(r_rev2.stdout)["ingested_notice_ids"]), ["n-corr-part", "n-dup", "n-only", "n-same-a", "n-same-b"])
        self.assertEqual(len(json.loads(st_rev.read_text(encoding="utf-8"))["items"]), 7, "flush-first then waiting-main.json must also produce 7 entries")

    def test_sync_discovers_unvisited_main_chat_persists_backfill_and_widens_ranges(self):
        add_thread(self.t3_home, "thread-brand-new-main", "proj-main", "Main", "2026-12-26T08:00:00Z")
        add_thread(self.t3_home, "thread-never-synced-main", "proj-main", "Main", "2026-12-26T08:00:00Z")
        add_thread(self.t3_home, "thread-lead-ignore", "proj-main", "Lead work", "2026-12-26T07:30:00Z")

        add_msg(self.t3_home, "ns-ask", "thread-never-synced-main", "user", "2026-12-26T07:20:00Z", "Unvisited chat question?", "user")
        add_msg(self.t3_home, "ns-ans", "thread-never-synced-main", "assistant", "2026-12-26T07:21:00Z", "Unvisited chat answer.")
        add_msg(self.t3_home, "lead-m", "thread-lead-ignore", "assistant", "2026-12-26T07:22:00Z", "Lead thread noise.")

        pad = "Padding sentence for batch splitting. " * 450
        add_msg(self.t3_home, "bf-17", "thread-brand-new-main", "assistant", "2026-12-17T10:00:00Z", "Backfill day 17. " + pad)
        add_msg(self.t3_home, "bf-18", "thread-brand-new-main", "assistant", "2026-12-18T10:00:00Z", "Backfill day 18. " + pad)
        add_msg(self.t3_home, "bf-20", "thread-brand-new-main", "assistant", "2026-12-19T01:00:00Z", "Backfill day 19a. " + pad)
        add_msg(self.t3_home, "bf-21", "thread-brand-new-main", "assistant", "2026-12-19T02:00:00Z", "Backfill day 19b. " + pad)

        st = self.tmp / "disc-state.json"
        calls_file = self.tmp / "disc-calls.txt"
        runner = self.tmp / "disc-model.py"
        runner.write_text(
            f"""#!/usr/bin/env python3
import json, sys
p = sys.stdin.read()
msg_part = p.split("<messages>", 1)[-1]
with open({str(calls_file)!r}, "a", encoding="utf-8") as f:
    for tag in ("Backfill day 17", "Backfill day 18", "Backfill day 19a", "Backfill day 19b"):
        if tag in msg_part: f.write(tag + "\\n")
adds = []
if "Unvisited chat answer" in p and "SAFETY CHECK" not in p:
    adds.append({{"subject": "Homelab", "kind": "answer", "title": "Homelab plan", "asked_message_id": "ns-ask", "request": "Unvisited chat question?", "result": "Unvisited chat answer.", "links": [], "source_message_id": "ns-ans"}})
for tag, mid in (("Backfill day 17", "bf-17"), ("Backfill day 18", "bf-18"), ("Backfill day 19a", "bf-20"), ("Backfill day 19b", "bf-21")):
    if tag in p and "SAFETY CHECK" not in p:
        adds.append({{"subject": "Backfill", "kind": "answer", "title": tag, "asked_message_id": mid, "request": tag, "result": tag, "links": [], "source_message_id": mid}})
print(json.dumps({{"adds": adds, "updates": [], "clears": [{{"id": "m-0001", "seen_message_id": "ns-ask"}}], "cost_usd": 0.001}}))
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
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-brand-new-main", "--since", "2026-12-26T08:00:00Z"],
            capture_output=True, text=True, env=env, timeout=30,
        )
        self.assertEqual(r0.returncode, 0, r0.stderr)
        s0 = json.loads(st.read_text(encoding="utf-8"))
        self.assertEqual([it["title"] for it in s0["items"]], ["Homelab plan"], "unvisited previous Main chat must be read from 7-day lookback even when --since is 08:00")
        self.assertEqual(s0["items"][0]["status"], "unread", "sync must never auto-clear items")

        r1 = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-brand-new-main", "--since", "2026-12-19T00:00:00Z", "--max-chunks", "1"],
            capture_output=True, text=True, env=env, timeout=30,
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertEqual(json.loads(r1.stdout)["remaining_chunks"], 1)

        r2 = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-brand-new-main", "--since", "2026-12-17T00:00:00Z", "--max-chunks", "1"],
            capture_output=True, text=True, env=env, timeout=30,
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(json.loads(r2.stdout)["remaining_chunks"], 2)

        r3 = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-brand-new-main", "--since", "2026-12-17T00:00:00Z"],
            capture_output=True, text=True, env=env, timeout=30,
        )
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assertEqual(json.loads(r3.stdout)["remaining_chunks"], 0)

        s_final = json.loads(st.read_text(encoding="utf-8"))
        titles = {it["title"] for it in s_final["items"]}
        for expected in ("Backfill day 17", "Backfill day 18", "Backfill day 19a", "Backfill day 19b"):
            self.assertIn(expected, titles, f"widening unfinished backfill must never skip {expected}")
        calls = calls_file.read_text(encoding="utf-8").splitlines()
        for expected in ("Backfill day 17", "Backfill day 18", "Backfill day 19a", "Backfill day 19b"):
            self.assertEqual(calls.count(expected), 1, f"{expected} must be processed exactly once")
        self.assertEqual(s_final["cursors"]["thread-brand-new-main"]["oldest_read_at"], "2026-12-17T00:00:00Z")
        self.assertNotIn("backfill_ranges", s_final["cursors"]["thread-brand-new-main"])

    def test_seen_predating_list_refused_in_both_runners(self):
        add_msg(self.t3_home, "owner-many-all", "thread-many", "user", "2026-12-26T08:06:00Z", "seen all", "user")
        add_msg(self.t3_home, "owner-early-all", "thread-many", "user", "2026-12-26T08:01:00Z", "seen all", "user")
        for name, runner in self.runners():
            st_m = self.tmp / f"many-{name}.json"
            lg_m = self.tmp / f"many-{name}.jsonl"
            self._seed_store(st_m)
            self.assertEqual(self.run_cli(runner, ["render", "--thread", "thread-many", "--since", "2026-12-25T08:30:00Z", "--save-shown"], state=st_m, log=lg_m).returncode, 0)
            self.assertEqual(self.run_cli(runner, ["seen", "all", "--thread", "thread-many", "--owner-message", "owner-early-all"], state=st_m, log=lg_m).returncode, 2)
            r_ok = self.run_cli(runner, ["seen", "all", "--thread", "thread-many", "--owner-message", "owner-many-all"], state=st_m, log=lg_m)
            self.assertEqual(r_ok.returncode, 0, f"{name}: {r_ok.stderr}")
            self.assertEqual(r_ok.stdout, "Cleared 2 items: Homelab plan, Fresh post-backlog item.\n")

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

    def test_sync_passes_scrubbed_board_items_and_records_links_file(self):
        st = self.tmp / "links-state.json"
        cache = self.tmp / "plane-context-cache.json"
        # 85 items with newest AGENT-785 first in recency-ordered list -> MUST appear in prompt (not dropped by alphabetical sort!)
        active_list = [
            {"key": "AGENT-785", "name": "Claims check with SecretCorpToken", "updated_at": "2026-12-27T07:00:00Z"},
            {"key": "AGENT-713", "name": "Allowances last until they renew", "updated_at": "2026-12-27T06:00:00Z"},
        ] + [
            {"key": f"AGENT-{i}", "name": f"Older item {i}", "updated_at": "2026-12-20T00:00:00Z"}
            for i in range(100, 183)
        ]
        cache.write_text(json.dumps({
            "version": 1,
            "active_titles": active_list,
            "active_decisions": [{"n": 9, "keys": ["AGENT-785"], "text": "Switch on second reader?"}],
            "items": {},
        }), encoding="utf-8")
        self.scrub_file.write_text("SecretCorpToken\n", encoding="utf-8")
        add_msg(
            self.t3_home, "asst-quote-1", "thread-links", "assistant", "2026-12-26T06:55:00Z",
            "## 9. Stop made-up claims\nSecond reader scored 17 of 29.",
        )
        add_msg(
            self.t3_home, "u-links-1", "thread-links", "user", "2026-12-26T07:00:00Z",
            "[Assistant quote](t3-citation://v1/env/thread-links/asst-quote-1?text=Second+reader+scored+17+of+29.&start=25) is this still being tested?",
            created_by="user",
        )
        prompt_dump = self.tmp / "links-prompt.txt"
        runner = self.tmp / "links-model.py"
        runner.write_text(
            f"""#!/usr/bin/env python3
import json, sys
from pathlib import Path
p = sys.stdin.read()
Path({str(prompt_dump)!r}).write_text(p, encoding="utf-8")
print(json.dumps({{"adds": [{{"subject": "Change workflow", "kind": "answer", "title": "Second reader status", "asked_message_id": "u-links-1", "request": "Asked if second reader is still being tested", "result": "Waiting — no answer yet.", "links": [], "source_message_id": "u-links-1", "board_items": ["AGENT-785"], "open_question": True}}], "updates": [], "clears": [], "cost_usd": 0.001}}))
""",
            encoding="utf-8",
        )
        runner.chmod(0o755)
        env = dict(
            os.environ,
            UNREAD_RESULTS_RUNNER=f"{sys.executable} {runner}",
            UNREAD_RESULTS_MODEL="test-small-model",
            UNREAD_RESULTS_STATE=str(st),
            UNREAD_RESULTS_LOG=str(self.tmp / "links-log.jsonl"),
            UNREAD_RESULTS_SCRUB_TERMS=str(self.scrub_file),
            FLEET_VIEW_T3_DB=str(self.db),
            UNREAD_RESULTS_SIGN_IN=str(self.sign_in),
            UNREAD_RESULTS_NOW=NOW,
        )
        r = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-links", "--since", "2026-12-26T06:50:00Z"],
            capture_output=True, text=True, env=env, timeout=30,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        prompt_text = prompt_dump.read_text(encoding="utf-8")
        self.assertIn("<board_items>", prompt_text)
        self.assertIn("AGENT-785", prompt_text)
        self.assertIn("Decision #9 -> AGENT-785", prompt_text)
        self.assertNotIn("SecretCorpToken", prompt_text)
        self.assertIn("[quoted under: ## 9. Stop made-up claims]", prompt_text)
        saved = json.loads(st.read_text(encoding="utf-8"))
        self.assertEqual(len(saved["items"]), 1)
        self.assertNotIn("board_items", saved["items"][0])
        links_path = st.with_suffix(".links.json")
        self.assertTrue(links_path.is_file())
        self.assertEqual(links_path.stat().st_mode & 0o777, 0o600)
        links = json.loads(links_path.read_text(encoding="utf-8"))
        self.assertEqual(links["items"]["m-0001"], {"board_items": ["AGENT-785"], "open_question": True})

        # Corrupt .links.json MUST fail sync BEFORE advancing cursors!
        st_bad = self.tmp / "links-bad-state.json"
        st_bad.with_suffix(".links.json").write_text("{broken", encoding="utf-8")
        env_bad = dict(env, UNREAD_RESULTS_STATE=str(st_bad))
        r_bad = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-links", "--since", "2026-12-26T06:50:00Z"],
            capture_output=True, text=True, env=env_bad, timeout=30,
        )
        self.assertEqual(r_bad.returncode, 1)
        bad_saved = json.loads(st_bad.read_text(encoding="utf-8"))
        self.assertEqual(bad_saved["items"], [], "sync must not commit items when .links.json fails")
        self.assertEqual(
            (bad_saved.get("cursors") or {}).get("thread-links", {}).get("message_id", ""),
            "",
            "sync must not advance cursors past lost assignments when .links.json fails",
        )

        # Corrupt plane-context-cache.json MUST also fail sync rather than silently dropping board context (2-astra-12)
        bad_dir = self.tmp / "bad-cache-dir"
        bad_dir.mkdir()
        (bad_dir / "plane-context-cache.json").write_text("{corrupt", encoding="utf-8")
        st_bad_cache = bad_dir / "state.json"
        env_bad_cache = dict(env, UNREAD_RESULTS_STATE=str(st_bad_cache))
        r_bad_cache = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-links", "--since", "2026-12-26T06:50:00Z"],
            capture_output=True, text=True, env=env_bad_cache, timeout=30,
        )
        self.assertEqual(r_bad_cache.returncode, 1)

    def test_check_pending_skips_model_and_preserves_quote_comment_text(self):
        """Part 2: --check-pending never invokes the runner and reports pending accurately;
        4-astra-2: citation comment= parameter is preserved beside the quoted passage."""
        st = self.tmp / "pending-state.json"
        add_msg(
            self.t3_home, "m-pend-1", "thread-pend", "user", "2026-12-26T10:00:00Z",
            "[Assistant quote](t3-citation://v1/env/thread-pend/a0?text=Old+snippet.&comment=Why+did+this+retry%3F) please check",
            created_by="user",
        )
        fail_runner = self.tmp / "must-not-run.py"
        fail_runner.write_text("#!/usr/bin/env python3\nimport sys\nsys.exit(99)\n", encoding="utf-8")
        fail_runner.chmod(0o755)
        env = dict(
            os.environ,
            UNREAD_RESULTS_RUNNER=f"{sys.executable} {fail_runner}",
            UNREAD_RESULTS_MODEL="test-small-model",
            UNREAD_RESULTS_STATE=str(st),
            UNREAD_RESULTS_LOG=str(self.tmp / "pend-log.jsonl"),
            UNREAD_RESULTS_SCRUB_TERMS=str(self.scrub_file),
            FLEET_VIEW_T3_DB=str(self.db),
            UNREAD_RESULTS_SIGN_IN=str(self.sign_in),
            UNREAD_RESULTS_NOW=NOW,
        )
        # 1. New message exists -> pending_messages=1, runner NOT called
        r1 = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-pend", "--check-pending"],
            capture_output=True, text=True, env=env, timeout=15,
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)
        info1 = json.loads(r1.stdout)
        self.assertEqual(info1["pending_messages"], 1)
        self.assertEqual(info1["pending_notices"], 0)

        # 2. Verify 4-astra-2 quote comment preservation via real sync with echo runner
        prompt_dump = self.tmp / "comment-prompt.txt"
        ok_runner = self.tmp / "ok-comment.py"
        ok_runner.write_text(
            f"""#!/usr/bin/env python3
import json, sys
from pathlib import Path
Path({str(prompt_dump)!r}).write_text(sys.stdin.read(), encoding="utf-8")
print(json.dumps({{"adds": [], "updates": [], "clears": [], "cost_usd": 0.001}}))
""",
            encoding="utf-8",
        )
        ok_runner.chmod(0o755)
        env_ok = dict(env, UNREAD_RESULTS_RUNNER=f"{sys.executable} {ok_runner}")
        r_sync = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-pend"],
            capture_output=True, text=True, env=env_ok, timeout=20,
        )
        self.assertEqual(r_sync.returncode, 0, r_sync.stderr)
        self.assertIn("Why did this retry?", prompt_dump.read_text(encoding="utf-8"))

        # 3. After sync cursor advanced -> --check-pending returns pending_messages=0 and skips runner!
        r2 = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-pend", "--check-pending"],
            capture_output=True, text=True, env=env, timeout=15,
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
        info2 = json.loads(r2.stdout)
        self.assertEqual(info2["pending_messages"], 0)
        self.assertEqual(info2["pending_notices"], 0)

    def test_round1_sequential_chunks_bare_checkin_skip_locked_and_ingested_notices(self):
        """Round 1 fixes:
        - 1-neon-2 / 1-astra-12: Multi-chunk sync reloads state between chunks so chunk 1 sees items added in chunk 0.
        - 1-astra-9: Bare 'catch me up' message skips model call cleanly without advancing cursor; --skip-if-locked returns immediately when locked.
        - 1-neon-5: --check-pending excludes already-ingested waiting-main notices.
        """
        st = self.tmp / "r1-state.json"
        # Create two chunks (>18 KB total): chunk 0 asks a question, chunk 1 answers it!
        pad = "background detail " * 550  # ~10 KB each
        add_msg(self.t3_home, "m-c0-q", "thread-r1", "user", "2026-12-26T10:00:00Z", "Did backup succeed? " + pad, created_by="user")
        add_msg(self.t3_home, "m-c0-a", "thread-r1", "assistant", "2026-12-26T10:01:00Z", "Checking backup now. " + pad, created_by="agent")
        add_msg(self.t3_home, "m-c1-a", "thread-r1", "assistant", "2026-12-26T10:02:00Z", "Backup succeeded cleanly.", created_by="agent")

        prompts_dir = self.tmp / "chunk-prompts"
        prompts_dir.mkdir()
        seq_runner = self.tmp / "seq-runner.py"
        seq_runner.write_text(
            f"""#!/usr/bin/env python3
import json, sys
from pathlib import Path
pdir = Path({str(prompts_dir)!r})
idx = len(list(pdir.glob("*.txt")))
prompt = sys.stdin.read()
(pdir / f"chunk-{{idx}}.txt").write_text(prompt, encoding="utf-8")
if idx == 0:
    print(json.dumps({{
        "adds": [{{"kind": "answer", "subject": "Backups", "title": "Backup status", "request": "Did backup succeed?", "result": "Waiting — no answer yet.", "asked_message_id": "m-c0-q", "source_message_id": "m-c0-a", "links": []}}],
        "updates": [], "clears": [], "cost_usd": 0.001,
    }}))
else:
    # Chunk 1 MUST see m-0001 added by chunk 0 in <state>!
    assert "m-0001" in prompt, "Chunk 1 did not see m-0001 from chunk 0!"
    print(json.dumps({{
        "adds": [],
        "updates": [{{"id": "m-0001", "result": "Backup succeeded cleanly.", "source_message_id": "m-c1-a"}}],
        "clears": [], "cost_usd": 0.001,
    }}))
""",
            encoding="utf-8",
        )
        seq_runner.chmod(0o755)
        env = dict(
            os.environ,
            UNREAD_RESULTS_RUNNER=f"{sys.executable} {seq_runner}",
            UNREAD_RESULTS_MODEL="test-small-model",
            UNREAD_RESULTS_STATE=str(st),
            UNREAD_RESULTS_LOG=str(self.tmp / "r1-log.jsonl"),
            UNREAD_RESULTS_SCRUB_TERMS=str(self.scrub_file),
            FLEET_VIEW_T3_DB=str(self.db),
            UNREAD_RESULTS_SIGN_IN=str(self.sign_in),
            UNREAD_RESULTS_NOW=NOW,
        )
        r = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-r1"],
            capture_output=True, text=True, env=env, timeout=30,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        saved = json.loads(st.read_text(encoding="utf-8"))
        self.assertEqual(len(saved["items"]), 1)
        self.assertEqual(saved["items"][0]["result"], "Backup succeeded cleanly.")

        # 1-astra-9: Bare 'catch me up' after cursor skips model runner completely without advancing cursor!
        add_msg(self.t3_home, "m-bare-1", "thread-r1", "user", "2026-12-26T10:10:00Z", "catch me up", created_by="user")
        fail_runner = self.tmp / "fail-bare.py"
        fail_runner.write_text("#!/usr/bin/env python3\nimport sys\nsys.exit(99)\n", encoding="utf-8")
        fail_runner.chmod(0o755)
        env_fail = dict(env, UNREAD_RESULTS_RUNNER=f"{sys.executable} {fail_runner}")
        r_bare = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-r1"],
            capture_output=True, text=True, env=env_fail, timeout=15,
        )
        self.assertEqual(r_bare.returncode, 0, r_bare.stderr)
        bare_info = json.loads(r_bare.stdout)
        self.assertTrue(bare_info.get("skipped_bare_checkin"))
        saved_after_bare = json.loads(st.read_text(encoding="utf-8"))
        self.assertEqual(saved_after_bare["cursors"]["thread-r1"]["message_id"], "m-c1-a")

        # 1-astra-9: --skip-if-locked returns immediately with skipped_locked=True when sync lock is held!
        import fcntl
        lock_file = Path(str(st) + ".sync.lock")
        with lock_file.open("a", encoding="utf-8") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                r_lock = subprocess.run(
                    [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-r1", "--skip-if-locked"],
                    capture_output=True, text=True, env=env_fail, timeout=10,
                )
                self.assertEqual(r_lock.returncode, 0, r_lock.stderr)
                self.assertTrue(json.loads(r_lock.stdout).get("skipped_locked"))
            finally:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

        # 1-neon-5: --check-pending excludes already-ingested waiting-main notices (real ingestion -> check-pending)!
        notices_file = self.tmp / "waiting-main.json"
        notices_file.write_text(json.dumps([
            {"id": "n-done-1", "from": "Coordinator", "at": 1766740000, "text": "Already ingested notice."},
        ]), encoding="utf-8")
        r_ing = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-r1", "--notices-only", "--notices-file", str(notices_file)],
            capture_output=True, text=True, env=env_fail, timeout=15,
        )
        self.assertEqual(r_ing.returncode, 0, r_ing.stderr)
        r_chk0 = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-r1", "--check-pending", "--notices-file", str(notices_file)],
            capture_output=True, text=True, env=env_fail, timeout=15,
        )
        self.assertEqual(r_chk0.returncode, 0, r_chk0.stderr)
        self.assertEqual(json.loads(r_chk0.stdout)["pending_notices"], 0)
        notices_file.write_text(json.dumps([
            {"id": "n-done-1", "from": "Coordinator", "at": 1766740000, "text": "Already ingested notice."},
            {"id": "n-new-2", "from": "Coordinator", "at": 1766740010, "text": "Fresh notice."},
        ]), encoding="utf-8")
        r_chk = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-r1", "--check-pending", "--notices-file", str(notices_file)],
            capture_output=True, text=True, env=env_fail, timeout=15,
        )
        self.assertEqual(r_chk.returncode, 0, r_chk.stderr)
        chk_info = json.loads(r_chk.stdout)
        self.assertEqual(chk_info["pending_notices"], 1)

        # 2-astra-4 / 2-astra-6 / 2-astra-7: --notices-only ingests waiting notices with ZERO model calls,
        # reports pending_messages, AND last_sync_at survives inside .links.json even if unread-results.json drops it!
        r_no = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-r1", "--notices-only", "--notices-file", str(notices_file)],
            capture_output=True, text=True, env=env_fail, timeout=15,
        )
        self.assertEqual(r_no.returncode, 0, r_no.stderr)
        no_info = json.loads(r_no.stdout)
        self.assertTrue(no_info.get("notices_only"))
        self.assertEqual(sorted(no_info.get("ingested_notice_ids") or []), ["n-done-1", "n-new-2"])
        self.assertEqual(no_info.get("pending_messages"), 0)

        # 2-astra-6: deleting last_sync_at from unread-results.json (simulating native Blood save-shown/seen) still preserves it in .links.json!
        st_doc = json.loads(st.read_text(encoding="utf-8"))
        st_doc.pop("last_sync_at", None)
        st.write_text(json.dumps(st_doc), encoding="utf-8")
        links_doc = json.loads(st.with_suffix(".links.json").read_text(encoding="utf-8"))
        self.assertTrue(links_doc.get("last_sync_at"))
        r_cp2 = subprocess.run(
            [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-r1", "--check-pending"],
            capture_output=True, text=True, env=env_fail, timeout=15,
        )
        self.assertEqual(r_cp2.returncode, 0, r_cp2.stderr)
        self.assertEqual(json.loads(r_cp2.stdout).get("last_sync_at"), links_doc["last_sync_at"])

        # 2-astra-7: --skip-if-locked while lock is held still reports already-ingested notice IDs!
        with lock_file.open("a", encoding="utf-8") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                r_lock2 = subprocess.run(
                    [sys.executable, "-I", str(PY_SCRIPT), "sync", "--thread", "thread-r1", "--skip-if-locked", "--notices-file", str(notices_file)],
                    capture_output=True, text=True, env=env_fail, timeout=10,
                )
                self.assertEqual(r_lock2.returncode, 0, r_lock2.stderr)
                l2 = json.loads(r_lock2.stdout)
                self.assertTrue(l2.get("skipped_locked"))
                self.assertEqual(sorted(l2.get("ingested_notice_ids") or []), ["n-done-1", "n-new-2"])
            finally:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

    def test_last_call_keep_open_work_and_lossless_cutover_parity(self):
        runners = [[sys.executable, "-I", str(PY_SCRIPT)]]
        if self.blood_bin:
            runners.append([str(self.blood_bin)])
        for runner in runners:
            st = self.tmp / f"seen-lc-{Path(runner[0]).name}.json"
            lg = self.tmp / f"seen-lc-{Path(runner[0]).name}.jsonl"
            links_sidecar = st.with_suffix(".links.json")
            items = [
                {
                    "id": "m-0001", "subject": "Homelab", "kind": "answer", "title": "Backup ok",
                    "request": "Check backup", "result": "Backup passed.",
                    "background": "Background: 2026-12-30 Backup check history.",
                    "links": [], "asked_at": "2026-12-30T01:00:00Z", "asked_message_id": "a1",
                    "updated_at": "2026-12-30T01:05:00Z", "recorded_at": "2026-12-30T01:06:00Z",
                    "source_message_id": "s1", "in_backlog": False, "status": "unread",
                },
                {
                    "id": "m-0002", "subject": "Reading reviews", "kind": "doc", "title": "Trust audit old",
                    "request": "Read audit", "result": "Old audit copy.",
                    "links": [
                        "https://shartifacts.example.invalid/view/ta1",
                        "https://shartifacts.example.invalid/view/ta1-extra",
                    ],
                    "asked_at": "2026-12-29T08:00:00Z", "asked_message_id": "a2",
                    "updated_at": "2026-12-29T09:00:00Z", "recorded_at": "2026-12-29T09:05:00Z",
                    "source_message_id": "s2", "in_backlog": False, "status": "unread",
                    "author_thread": "mcp:author-audit-only",
                },
                {
                    "id": "m-0003", "subject": "Reading reviews", "kind": "doc", "title": "Trust audit newest",
                    "request": "Read audit", "result": "Newest audit copy.",
                    "links": ["https://shartifacts.example.invalid/view/ta1#top"],
                    "asked_at": "2026-12-29T10:00:00Z", "asked_message_id": "a3",
                    "updated_at": "2026-12-29T11:00:00Z", "recorded_at": "2026-12-29T11:05:00Z",
                    "source_message_id": "s3", "in_backlog": False, "status": "unread",
                },
                {
                    "id": "m-0004", "subject": "Questions", "kind": "answer", "title": "Legacy open question",
                    "request": "Did we order cords?", "result": "Checking with lead.",
                    "links": [], "asked_at": "2026-12-28T01:00:00Z", "asked_message_id": "a4",
                    "updated_at": "2026-12-28T01:05:00Z", "recorded_at": "2026-12-28T01:06:00Z",
                    "source_message_id": "s4", "in_backlog": False, "status": "unread",
                },
                {
                    "id": "m-0005", "subject": "Chores", "kind": "chore", "title": "Plug in cable",
                    "request": "Plug in cable", "result": "Needs owner action.",
                    "links": [], "asked_at": "2026-12-28T02:00:00Z", "asked_message_id": "a5",
                    "updated_at": "2026-12-28T02:05:00Z", "recorded_at": "2026-12-28T02:06:00Z",
                    "source_message_id": "s5", "in_backlog": False, "status": "unread",
                },
                {
                    "id": "m-0006", "subject": "Shopping", "kind": "doc", "title": "Tesla P4 eBay listing",
                    "request": "Review listing", "result": "Found listing.",
                    "links": ["https://www.ebay.com/itm/123456"],
                    "asked_at": "2026-12-28T20:00:00Z", "asked_message_id": "a6",
                    "updated_at": "2026-12-28T20:05:00Z", "recorded_at": "2026-12-28T20:06:00Z",
                    "source_message_id": "s6", "in_backlog": False, "status": "unread",
                },
                {
                    "id": "m-0007", "subject": "Reading reviews", "kind": "doc", "title": "Summary mentioning trust audit",
                    "request": "Read summary", "result": "Links to summary and trust audit.",
                    "links": [
                        "https://shartifacts.example.invalid/view/summary1",
                        "https://shartifacts.example.invalid/view/ta1",
                    ],
                    "asked_at": "2026-12-30T00:00:00Z", "asked_message_id": "a7",
                    "updated_at": "2026-12-30T00:05:00Z", "recorded_at": "2026-12-30T00:06:00Z",
                    "source_message_id": "s7", "in_backlog": False, "status": "unread",
                },
            ]
            st.write_text(json.dumps({"version": 1, "seq": 10, "cursors": {}, "backlog": None, "last_shown": {}, "items": items}), encoding="utf-8")
            links_sidecar.write_text(json.dumps({"items": {"m-0004": {"open_question": True}}}), encoding="utf-8")

            th_lc = self.tmp / f"seen-lc-t3-{Path(runner[0]).name}"
            db_lc = th_lc / "userdata/statev2.sqlite"
            add_msg(th_lc, "init-owner", "thread-main", "user", "2026-12-30T01:00:00Z", "catch me up", "user")

            def post_reply(mid, ts_iso, text, streaming=False):
                add_msg(th_lc, mid, "thread-main", "assistant", ts_iso, text, streaming=streaming)

            # 1. Catch-up 1 saved; interrupted before reply + two runs in a row -> nothing advances
            r1 = self.run_cli(runner, ["render", "--thread", "thread-main", "--db", str(db_lc), "--check-in-id", "ci-1", "--save-shown"], state=st, log=lg, now="2026-12-30T01:10:00Z")
            self.assertEqual(r1.returncode, 0, r1.stderr)
            self.assertIn("Talk with author: t3-thread://v2/local/mcp:author-audit-only", r1.stdout)
            self.assertNotIn("LAST TIME SHOWN", r1.stdout)

            # Interrupted in the middle (streaming=True) and partial reply missing m-0001 -> nothing advances
            post_reply("rep-stream", "2026-12-30T01:11:00Z", "Backup ok — Backup passed.", streaming=True)
            post_reply("rep-partial", "2026-12-30T01:12:00Z", "Only talking about Trust audit newest here.", streaming=False)
            r1_retry = self.run_cli(runner, ["render", "--thread", "thread-main", "--db", str(db_lc), "--check-in-id", "ci-1b", "--save-shown"], state=st, log=lg, now="2026-12-30T01:13:00Z")
            self.assertEqual(r1_retry.returncode, 0, r1_retry.stderr)
            self.assertNotIn("LAST TIME SHOWN", r1_retry.stdout)

            # Normal finished reply carrying m-0001 -> Catch-up 2 shows LAST TIME SHOWN
            post_reply("rep-1", "2026-12-30T01:15:00Z", "1. Backup ok — Backup passed.", streaming=False)
            r2 = self.run_cli(runner, ["render", "--thread", "thread-main", "--since", "2026-12-30T01:10:00Z", "--db", str(db_lc), "--check-in-id", "ci-2", "--save-shown"], state=st, log=lg, now="2026-12-30T01:20:00Z")
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertIn("LAST TIME SHOWN", r2.stdout)

            # Casual mention of last-call item WITHOUT warning (even containing everyday word 'keep') does NOT auto-clear it
            post_reply("rep-casual-lc", "2026-12-30T01:22:00Z", "I will keep an eye on Backup ok later.", streaming=False)
            # Adjacent-item warning leak guard: warning on item 2 must NOT auto-clear item 1!
            post_reply("rep-adj-lc", "2026-12-30T01:22:30Z", "1. Backup ok — Backup passed.\n2. Other item — LAST TIME SHOWN.", streaming=False)
            r2_still = self.run_cli(runner, ["render", "--thread", "thread-main", "--since", "2026-12-30T01:10:00Z", "--db", str(db_lc), "--check-in-id", "ci-2b", "--save-shown"], state=st, log=lg, now="2026-12-30T01:23:00Z")
            self.assertEqual(r2_still.returncode, 0, r2_still.stderr)
            self.assertIn("LAST TIME SHOWN", r2_still.stdout)

            # Missing-DB confirm-shown must fail closed (non-zero) instead of silently succeeding
            r_nodb = self.run_cli(runner, ["confirm-shown", "--thread", "thread-main", "--db", str(self.tmp / "nonexistent-db.sqlite")], state=st, log=lg, now="2026-12-30T01:23:30Z")
            self.assertNotEqual(r_nodb.returncode, 0)

            # Default show (without --save-shown) prints unnumbered bullets and --id clear hint
            r_show_bul = self.run_cli(runner, ["show", "Homelab"], state=st, log=lg)
            self.assertEqual(r_show_bul.returncode, 0, r_show_bul.stderr)
            self.assertIn("- [m-0001]", r_show_bul.stdout)
            self.assertIn("seen --id", r_show_bul.stdout)

            post_reply("rep-2", "2026-12-30T01:25:00Z", "1. Backup ok — LAST TIME SHOWN.", streaming=False)
            r3 = self.run_cli(runner, ["render", "--thread", "thread-main", "--since", "2026-12-30T01:10:00Z", "--db", str(db_lc), "--check-in-id", "ci-3", "--save-shown"], state=st, log=lg, now="2026-12-30T01:30:00Z")
            self.assertEqual(r3.returncode, 0, r3.stderr)
            self.assertNotIn("Backup ok", r3.stdout)
            self.assertIn("Trust audit newest", r3.stdout)

            rseen = self.run_cli(runner, ["show", "--seen"], state=st, log=lg)
            self.assertEqual(rseen.returncode, 0, rseen.stderr)
            self.assertIn("[auto-cleared]", rseen.stdout)

            rk = self.run_cli(runner, ["keep", "--id", "m-0001", "--thread", "thread-main"], state=st, log=lg)
            self.assertEqual(rk.returncode, 0, rk.stderr)
            self.assertIn("Kept 1 item", rk.stdout)

            rk_sub = self.run_cli(runner, ["keep", "--subject", "Homelab", "--thread", "thread-main"], state=st, log=lg)
            self.assertEqual(rk_sub.returncode, 0, rk_sub.stderr)
            self.assertIn("Kept 1 item", rk_sub.stdout)

            r_bad_keep = self.run_cli(runner, ["keep", "--subject", "NoSuchTopic", "--thread", "thread-main"], state=st, log=lg)
            self.assertEqual(r_bad_keep.returncode, 2)

            r4 = self.run_cli(runner, ["render", "--thread", "thread-main", "--since", "2026-12-30T01:10:00Z", "--db", str(db_lc), "--check-in-id", "ci-4", "--save-shown"], state=st, log=lg, now="2026-12-30T01:40:00Z")
            self.assertEqual(r4.returncode, 0, r4.stderr)
            self.assertIn("LAST TIME SHOWN", r4.stdout)
            post_reply("rep-4", "2026-12-30T01:45:00Z", "1. Backup ok — LAST TIME SHOWN.", streaming=False)

            r4b = self.run_cli(runner, ["render", "--thread", "thread-main", "--since", "2026-12-30T01:10:00Z", "--db", str(db_lc), "--check-in-id", "ci-4b", "--save-shown"], state=st, log=lg, now="2026-12-30T01:50:00Z")
            self.assertEqual(r4b.returncode, 0, r4b.stderr)
            self.assertIn("LAST TIME SHOWN", r4b.stdout)
            post_reply("rep-4b", "2026-12-30T01:55:00Z", "1. Backup ok — LAST TIME SHOWN.", streaming=False)
            self.run_cli(runner, ["confirm-shown", "--thread", "thread-main", "--db", str(db_lc)], state=st, log=lg, now="2026-12-30T01:56:00Z")

            ru = self.run_cli(runner, ["unseen", "m-0001"], state=st, log=lg)
            self.assertEqual(ru.returncode, 0, ru.stderr)
            self.assertIn("Restored 1 item.", ru.stdout)

            # --page-file refuses unknown ID and moves nothing; also ignores prose cross-refs
            bad_page = self.tmp / f"bad-page-{Path(runner[0]).name}.md"
            bad_page.write_text("Note: see [m-0004] for background.\n- [m-0001] Backup ok\n- [m-9999] Missing item\n", encoding="utf-8")
            r_bad_cut = self.run_cli(
                runner,
                ["cutover", "--id", "cut-bad", "--url", "https://shartifacts.example.invalid/view/cut1", "--page-file", str(bad_page)],
                state=st, log=lg,
            )
            self.assertEqual(r_bad_cut.returncode, 2)
            self.assertIn("m-9999", r_bad_cut.stderr)

            # --page-file refuses stale published timestamp, undated entry, and index-only/missing-link entry
            stale_page = self.tmp / f"stale-page-{Path(runner[0]).name}.md"
            stale_page.write_text("- [m-0001] (2026-12-20T00:00:00Z) Backup ok — Backup passed.\n", encoding="utf-8")
            r_stale_cut = self.run_cli(
                runner,
                ["cutover", "--id", "cut-stale", "--url", "https://shartifacts.example.invalid/view/cut1", "--page-file", str(stale_page)],
                state=st, log=lg,
            )
            self.assertEqual(r_stale_cut.returncode, 2)
            self.assertIn("stale", r_stale_cut.stderr.lower())

            undated_page = self.tmp / f"undated-page-{Path(runner[0]).name}.md"
            undated_page.write_text("- [m-0001] Backup ok — Backup passed.\n", encoding="utf-8")
            self.assertEqual(
                self.run_cli(runner, ["cutover", "--id", "cut-ud", "--url", "https://shartifacts.example.invalid/view/cut1", "--page-file", str(undated_page)], state=st, log=lg).returncode,
                2,
            )

            # Separate negative tests: missing result text, missing secondary link, --before rejected
            no_res_page = self.tmp / f"no-res-page-{Path(runner[0]).name}.md"
            no_res_page.write_text("- [m-0001] (2026-12-30T01:05:00Z) Backup ok\n", encoding="utf-8")
            self.assertEqual(
                self.run_cli(runner, ["cutover", "--id", "cut-nores", "--url", "https://shartifacts.example.invalid/view/cut1", "--page-file", str(no_res_page)], state=st, log=lg).returncode,
                2,
            )

            no_link_page = self.tmp / f"no-link-page-{Path(runner[0]).name}.md"
            no_link_page.write_text("- [m-0002] (2026-12-29T09:00:00Z) Trust audit old — Old audit copy. https://shartifacts.example.invalid/view/ta1-extra\n", encoding="utf-8")
            self.assertEqual(
                self.run_cli(runner, ["cutover", "--id", "cut-nolink", "--url", "https://shartifacts.example.invalid/view/cut1", "--page-file", str(no_link_page)], state=st, log=lg).returncode,
                2,
            )

            self.assertEqual(
                self.run_cli(runner, ["cutover", "--id", "cut-bef", "--url", "https://shartifacts.example.invalid/view/cut1", "--page-file", str(no_res_page), "--before", "2026-12-29T00:00:00Z"], state=st, log=lg).returncode,
                2,
            )

            # --page-file moves EXACTLY listed IDs (verifying date + result/links) and merges distinct links + newest recorded author from m-0002 onto m-0003
            good_page = self.tmp / f"good-page-{Path(runner[0]).name}.md"
            good_page.write_text(
                "# Archive\nProse cross-ref to m-0004 must be ignored.\n"
                "- [m-0001] (2026-12-30T01:05:00.500Z) Backup ok — Backup passed.\n"
                "- [m-0002] (2026-12-29T09:00:00Z) Trust audit old — Old audit copy. https://shartifacts.example.invalid/view/ta1 https://shartifacts.example.invalid/view/ta1-extra\n",
                encoding="utf-8",
            )
            # --expect-count mismatch is rejected (exit 2), exact count (2) succeeds, millisecond timestamp and exact link case work
            self.assertEqual(
                self.run_cli(
                    runner,
                    ["cutover", "--id", "cut-cnt", "--url", "https://shartifacts.example.invalid/view/cut1", "--page-file", str(good_page), "--expect-count", "3"],
                    state=st, log=lg,
                ).returncode,
                2,
            )

            # Case-mismatched path in link is rejected (exit 2)
            bad_case_page = self.tmp / f"bad-case-page-{Path(runner[0]).name}.md"
            bad_case_page.write_text("- [m-0002] (2026-12-29T09:00:00.123Z) Trust audit old — Old audit copy. https://shartifacts.example.invalid/view/TA1 https://shartifacts.example.invalid/view/ta1-extra\n", encoding="utf-8")
            self.assertEqual(
                self.run_cli(runner, ["cutover", "--id", "cut-case", "--url", "https://shartifacts.example.invalid/view/cut1", "--page-file", str(bad_case_page)], state=st, log=lg).returncode,
                2,
            )

            rcut = self.run_cli(
                runner,
                ["cutover", "--id", "cut-1", "--url", "https://shartifacts.example.invalid/view/cut1", "--page-file", str(good_page), "--expect-count", "2"],
                state=st, log=lg,
            )
            self.assertEqual(rcut.returncode, 0, rcut.stderr)
            self.assertIn("Archived 2 items into cutover cut-1.", rcut.stdout)
            after_cut = {it["id"]: it for it in json.loads(st.read_text(encoding="utf-8"))["items"]}
            self.assertEqual(after_cut["m-0001"]["status"], "auto_cleared")
            self.assertEqual(after_cut["m-0001"].get("background"), "Background: 2026-12-30 Backup check history.")
            self.assertEqual(after_cut["m-0002"]["status"], "auto_cleared")
            self.assertEqual(after_cut["m-0003"]["status"], "unread")
            self.assertIn("https://shartifacts.example.invalid/view/ta1-extra", after_cut["m-0003"]["links"])
            self.assertEqual(after_cut["m-0003"].get("author_thread"), "mcp:author-audit-only")
            self.assertEqual(after_cut["m-0004"]["status"], "unread")
            self.assertEqual(after_cut["m-0005"]["status"], "unread")
            self.assertEqual(after_cut["m-0006"]["status"], "unread")
            self.assertEqual(after_cut["m-0007"]["status"], "unread")
            self.assertEqual(after_cut["m-0006"]["kind"], "doc")

            # Archive line stays across interrupted run AND bare URL mention, retires after finished reply with banner wording, keep --archive holds 1 extra showing
            r_after_cut = self.run_cli(runner, ["render", "--thread", "thread-main", "--since", "2026-12-30T02:00:00Z", "--db", str(db_lc), "--check-in-id", "ci-5", "--save-shown"], state=st, log=lg, now="2026-12-30T02:05:00Z")
            self.assertIn("LAST TIME SHOWN:", r_after_cut.stdout)
            post_reply("rep-cut-bare", "2026-12-30T02:05:30Z", "Looked at the archive at https://shartifacts.example.invalid/view/cut1 earlier.", streaming=False)
            r_cut_int = self.run_cli(runner, ["render", "--thread", "thread-main", "--since", "2026-12-30T02:00:00Z", "--db", str(db_lc), "--check-in-id", "ci-5b", "--save-shown"], state=st, log=lg, now="2026-12-30T02:06:00Z")
            self.assertIn("LAST TIME SHOWN:", r_cut_int.stdout)
            post_reply("rep-cut-1", "2026-12-30T02:07:00Z", "LAST TIME SHOWN: Older finished work archive moved to https://shartifacts.example.invalid/view/cut1", streaming=False)
            # Cross-thread confirm-shown from a fresh Main thread still confirms thread-main's reply!
            self.run_cli(runner, ["confirm-shown", "--thread", "thread-main-fresh", "--db", str(db_lc)], state=st, log=lg, now="2026-12-30T02:08:00Z")
            rk_arch = self.run_cli(runner, ["keep", "--archive"], state=st, log=lg)
            self.assertEqual(rk_arch.returncode, 0, rk_arch.stderr)
            r_arch_again = self.run_cli(runner, ["render", "--thread", "thread-main", "--since", "2026-12-30T02:00:00Z", "--db", str(db_lc), "--check-in-id", "ci-6", "--save-shown"], state=st, log=lg, now="2026-12-30T02:10:00Z")
            self.assertIn("LAST TIME SHOWN:", r_arch_again.stdout)
            post_reply("rep-cut-2", "2026-12-30T02:12:00Z", "LAST TIME SHOWN: Permanent archive https://shartifacts.example.invalid/view/cut1", streaming=False)
            r_arch_gone = self.run_cli(runner, ["render", "--thread", "thread-main", "--since", "2026-12-30T02:00:00Z", "--db", str(db_lc), "--check-in-id", "ci-7", "--save-shown"], state=st, log=lg, now="2026-12-30T02:15:00Z")
            self.assertNotIn("LAST TIME SHOWN:", r_arch_gone.stdout)

            # Simulate an update AFTER cutover adding a new link and newer author onto m-0003, then restore-cutover MUST preserve both!
            cur_doc = json.loads(st.read_text(encoding="utf-8"))
            for it in cur_doc["items"]:
                if it["id"] == "m-0003":
                    it["links"].append("https://shartifacts.example.invalid/view/AddedLater?v=2#sec")
                    it["author_thread"] = "mcp:newer-author-after-cutover"
            st.write_text(json.dumps(cur_doc, indent=2) + "\n", encoding="utf-8")

            ru_cut = self.run_cli(runner, ["unseen", "m-0001"], state=st, log=lg)
            self.assertEqual(ru_cut.returncode, 0, ru_cut.stderr)
            self.assertIn("Restored 1 item.", ru_cut.stdout)

            rres = self.run_cli(runner, ["restore-cutover", "--id", "cut-1"], state=st, log=lg)
            self.assertEqual(rres.returncode, 0, rres.stderr)
            self.assertIn("Restored 1 cutover item.", rres.stdout)
            after_res = {it["id"]: it for it in json.loads(st.read_text(encoding="utf-8"))["items"]}
            self.assertEqual(after_res["m-0001"].get("background"), "Background: 2026-12-30 Backup check history.")
            self.assertNotIn("https://shartifacts.example.invalid/view/ta1-extra", after_res["m-0003"]["links"])
            self.assertIn("https://shartifacts.example.invalid/view/AddedLater?v=2#sec", after_res["m-0003"]["links"])
            self.assertEqual(after_res["m-0003"].get("author_thread"), "mcp:newer-author-after-cutover")

    def test_apply_ops_update_reset_reopen_chore_and_unresolved_notice(self):
        store = {
            "version": 1, "seq": 1, "cursors": {}, "backlog": None, "last_shown": {},
            "items": [
                {
                    "id": "m-0001", "subject": "Homelab", "kind": "answer", "title": "Fan check",
                    "request": "Check fan", "result": "Fan ok.", "links": [],
                    "asked_at": "2026-12-30T01:00:00Z", "asked_message_id": "a1",
                    "updated_at": "2026-12-30T01:05:00Z", "recorded_at": "2026-12-30T01:06:00Z",
                    "source_message_id": "s1", "in_backlog": False, "status": "auto_cleared",
                    "shown_count": 1, "auto_cleared_at": "2026-12-30T02:00:00Z",
                    "auto_cleared_version_at": "2026-12-30T01:05:00Z",
                }
            ],
        }
        # Equal-timestamp content correction reopens auto-cleared item and resets shown_count
        UR.apply_ops(
            store,
            {"updates": [{"id": "m-0001", "result": "Fan speed adjusted to 40%.", "source_message_id": "s2", "updated_at": "2026-12-30T01:05:00Z"}], "adds": []},
            self.db,
            self.sign_in,
        )
        self.assertEqual(store["items"][0]["status"], "unread")
        self.assertEqual(store["items"][0]["shown_count"], 0)

        # Chore add stays protected as open work
        UR.apply_ops(
            store,
            {"updates": [], "adds": [{"subject": "Chores", "kind": "chore", "title": "Plug cable", "request": "Plug in patch cable", "result": "Waiting on you.", "open_work": True, "source_message_id": "s3", "asked_at": "2026-12-30T02:10:00Z"}]},
            self.db,
            self.sign_in,
        )
        chore_item = [it for it in store["items"] if it["title"] == "Plug cable"][0]
        self.assertEqual(chore_item["kind"], "chore")
        self.assertTrue(UR.is_open_work(chore_item))

        # Real verbatim Unresolved: notice (notice:unres-1) stays protected as open work, then resolves via background classification update
        nid = UR._append_verbatim_notice_item(store, "notice:unres-1", "2026-12-30T02:15:00Z", "mcp:lead-1", "Unresolved: backup failed on node 2.", "2026-12-30T02:15:00Z")
        nid3 = UR._append_verbatim_notice_item(store, "notice:unres-2", "2026-12-30T02:16:00Z", "mcp:lead-1", "Unresolved: backup failed on node 3.", "2026-12-30T02:16:00Z")
        unres = [it for it in store["items"] if it["id"] == nid][0]
        unres3 = [it for it in store["items"] if it["id"] == nid3][0]
        self.assertTrue(UR.is_verbatim_notice_item(unres))
        self.assertEqual(unres["kind"], "unresolved")
        self.assertTrue(UR.is_open_work(unres))
        fix_id = UR._append_verbatim_notice_item(store, "notice:fix-1", "2026-12-30T02:20:00Z", "mcp:lead-1", "Backup on node 2 now succeeded.", "2026-12-30T02:20:00Z")
        fix_it = [it for it in store["items"] if it["id"] == fix_id][0]
        # Before background classification runs, fix_it has needs_classify=True and stays protected (never uses up a showing)
        self.assertTrue(fix_it.get("needs_classify"))
        self.assertTrue(UR.is_open_work(fix_it))
        # Classification UPDATE resolves ONLY node 2 (leaving node 3 open!) and attaches both texts so he sees it once as fixed
        UR.apply_ops(
            store,
            {"updates": [{"id": fix_id, "kind": "news", "open_work": False, "resolves_id": nid, "source_message_id": f"classify:{fix_id}"}], "adds": []},
            self.db,
            self.sign_in,
        )
        self.assertFalse(fix_it.get("needs_classify"))
        self.assertIn("Unresolved: backup failed on node 2.", fix_it["result"])
        self.assertIn("Backup on node 2 now succeeded.", fix_it["result"])
        self.assertEqual(unres["kind"], "news")
        self.assertFalse(UR.is_open_work(unres))
        self.assertEqual(unres3["kind"], "unresolved")
        self.assertTrue(UR.is_open_work(unres3))

        # Plain-English chore "Plug in patch cable": stays protected before classification, promoted to kind='chore' by background sync, never loses a showing on model failure
        cid = UR._append_verbatim_notice_item(store, "notice:chore-1", "2026-12-30T02:35:00Z", "mcp:lead-2", "Plug in patch cable", "2026-12-30T02:35:00Z")
        ch_n = [it for it in store["items"] if it["id"] == cid][0]
        self.assertTrue(ch_n.get("needs_classify"))
        self.assertTrue(UR.is_open_work(ch_n))
        # Before classification (or if model call fails), confirm-shown must NOT advance shown_count
        store["last_shown"]["th-cls"] = {"utc": "2026-12-30T02:36:00Z", "ids": [cid], "versions": {cid: "2026-12-30T02:35:00Z"}}
        UR.apply_confirm_shown(store, "th-cls", ["1. Plug in patch cable — LAST TIME SHOWN."], "2026-12-30T02:37:00Z")
        self.assertEqual(int(ch_n.get("shown_count") or 0), 0)
        self.assertEqual(ch_n["status"], "unread")
        UR.apply_ops(
            store,
            {"updates": [{"id": cid, "kind": "chore", "open_work": True, "source_message_id": f"classify:{cid}"}], "adds": []},
            self.db,
            self.sign_in,
        )
        self.assertFalse(ch_n.get("needs_classify"))
        self.assertEqual(ch_n["kind"], "chore")
        self.assertTrue(UR.is_open_work(ch_n))
        self.assertEqual(UR.effective_author_thread({"request": "Saved update from mcp:73124055-f673-4d34-b32d-76e7b74320f2"}), "mcp:73124055-f673-4d34-b32d-76e7b74320f2")

        # Sibling items sharing first 3 title words OR identical titles do NOT cross-confirm each other
        store["items"].extend([
            {"id": "m-0914", "subject": "Saved news", "kind": "news", "title": "Cluster health check completed on rack", "request": "Saved", "result": "Rack 1 temperatures normal at 32C.", "links": [], "asked_at": "2026-12-30T02:00:00Z", "updated_at": "2026-12-30T02:00:00Z", "status": "unread", "shown_count": 0},
            {"id": "m-0916", "subject": "Saved news", "kind": "news", "title": "Cluster health check completed on rack", "request": "Saved", "result": "Rack 2 power draw dropped to 180W.", "links": [], "asked_at": "2026-12-30T02:01:00Z", "updated_at": "2026-12-30T02:01:00Z", "status": "unread", "shown_count": 0},
            {"id": "m-0438", "subject": "Saved news", "kind": "news", "title": "Cluster health check alpha", "request": "Saved", "result": "Alpha ok.", "links": [], "asked_at": "2026-12-30T02:02:00Z", "updated_at": "2026-12-30T02:02:00Z", "status": "unread", "shown_count": 0},
            {"id": "m-0442", "subject": "Saved news", "kind": "news", "title": "Cluster health check beta", "request": "Saved", "result": "Beta ok.", "links": [], "asked_at": "2026-12-30T02:03:00Z", "updated_at": "2026-12-30T02:03:00Z", "status": "unread", "shown_count": 0},
        ])
        store["last_shown"]["th-sib"] = {
            "utc": "2026-12-30T02:05:00Z",
            "ids": ["m-0914", "m-0916", "m-0438", "m-0442"],
            "versions": {"m-0914": "2026-12-30T02:00:00Z", "m-0916": "2026-12-30T02:01:00Z", "m-0438": "2026-12-30T02:02:00Z", "m-0442": "2026-12-30T02:03:00Z"},
        }
        UR.apply_confirm_shown(
            store, "th-sib",
            ["1. Cluster health check completed on rack — Rack 1 temperatures normal at 32C.\n3. Cluster health check alpha — Alpha ok."],
            "2026-12-30T02:06:00Z",
        )
        by_i = {it["id"]: it for it in store["items"]}
        self.assertEqual(by_i["m-0914"]["shown_count"], 1)
        self.assertEqual(by_i["m-0916"]["shown_count"], 0)
        self.assertEqual(by_i["m-0438"]["shown_count"], 1)
        self.assertEqual(by_i["m-0442"]["shown_count"], 0)

        # Direct question with open_question=True -> update with open_question=False clears open_work
        UR.apply_ops(
            store,
            {"updates": [], "adds": [{"subject": "Questions", "kind": "question", "title": "Cable length", "request": "How long is the cable?", "result": "Has not been answered yet.", "open_question": True, "source_message_id": "s5", "asked_at": "2026-12-30T02:25:00Z"}]},
            self.db,
            self.sign_in,
        )
        q_item = [it for it in store["items"] if it["title"] == "Cable length"][0]
        self.assertTrue(UR.is_open_work(q_item))
        UR.apply_ops(
            store,
            {"updates": [{"id": q_item["id"], "result": "It is 3 meters.", "open_question": False, "source_message_id": "s6", "updated_at": "2026-12-30T02:30:00Z"}], "adds": []},
            self.db,
            self.sign_in,
        )
        self.assertFalse(UR.is_open_work(q_item))

        # keep --subject matches displayed board heading via display_groups
        store["last_shown"]["th-dg"] = {"utc": "2026-12-30T02:36:00Z", "ids": [q_item["id"]], "versions": {q_item["id"]: "2026-12-30T02:30:00Z"}, "display_groups": {"Network Hardware Board Heading": [q_item["id"]]}}
        k_ids, _, _ = UR.apply_keep(store, "th-dg", [], [], "Network Hardware Board Heading", False)
        self.assertEqual(k_ids, [q_item["id"]])

        # Duplicate replay with corrected background resets shown_count and reopens
        q_item["status"] = "auto_cleared"
        q_item["shown_count"] = 1
        q_item["auto_cleared_version_at"] = "2026-12-30T02:30:00Z"
        UR.apply_ops(
            store,
            {"updates": [], "adds": [{"subject": "Questions", "kind": "answer", "title": "Cable length", "request": "How long is the cable?", "result": "It is 3 meters.", "background": "Background: measured with tape.", "source_message_id": "s6", "asked_at": "2026-12-30T02:25:00Z", "updated_at": "2026-12-30T02:30:00Z"}]},
            self.db,
            self.sign_in,
        )
        self.assertEqual(q_item["status"], "unread")
        self.assertEqual(q_item["shown_count"], 0)
        self.assertEqual(q_item.get("background"), "Background: measured with tape.")


if __name__ == "__main__":
    unittest.main()
