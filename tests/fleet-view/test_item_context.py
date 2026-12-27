"""Tests for item_context.py and fleet-view owner context colocation (AGENT-736)."""
from __future__ import annotations

from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from urllib.parse import quote_plus

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "dot_local/share/agent-harness/workflow_clients"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import item_context as ic
import sqlite_fixture as sf

FLEET_VIEW = ROOT / "dot_local/bin/executable_fleet-view"


class FakePlaneServer:
    def __init__(self, items: dict[str, dict], comments: dict[str, list[dict]] | None = None, force_status: int | None = None):
        self.items = items
        self.comments = comments or {}
        self.force_status = force_status
        self.calls: list[str] = []
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                parent.calls.append(self.path)
                if self.headers.get("X-API-Key") != "test-key":
                    self.send_response(401)
                    self.end_headers()
                    return
                if parent.force_status is not None and "/projects/" in self.path and "/issues/?" in self.path:
                    self.send_response(parent.force_status)
                    if parent.force_status == 429:
                        self.send_header("Retry-After", "60")
                    self.end_headers()
                    return
                if self.path.endswith("/projects/"):
                    body = {"results": [{"id": "proj-agent", "identifier": "AGENT"}]}
                elif "/projects/proj-agent/issues/?" in self.path:
                    want_desc = "description_html" in self.path
                    rows = []
                    for k, it in parent.items.items():
                        seq = int(k.split("-")[1])
                        row = {
                            "id": it["id"],
                            "sequence_id": seq,
                            "name": it["name"],
                            "updated_at": it["updated_at"],
                            "state": "st-1",
                        }
                        if want_desc:
                            row["description_html"] = it.get("description_html", "")
                        rows.append(row)
                    body = {"results": rows, "next_page_results": False}
                elif "/work-items/" in self.path:
                    k = self.path.rstrip("/").split("/")[-1]
                    if k not in parent.items:
                        self.send_response(404)
                        self.end_headers()
                        return
                    body = parent.items[k]
                elif "/comments/" in self.path:
                    issue_id = self.path.split("/issues/")[1].split("/")[0]
                    body = {"results": parent.comments.get(issue_id, [])}
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                raw = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class ItemContextPureTests(unittest.TestCase):
    def test_parse_plane_description_modern_and_legacy_and_elsewhere_answered(self):
        desc = (
            "<p>Michael, 24 December 2026, 20:13Z: \"Why do we only have 10?\"</p>"
            "<p>keep everything until I say seen</p>"
            "<p>Said: t3:main-1/msg-1</p>"
            "<p>Finished when: items persist until acknowledged.</p>"
            "<p>Elsewhere: small models check => answered: Small models caught 8 of 10.</p>"
            "<p>also why are we still burning Claude so fast</p>"
            "<p>Said: t3:main-1/msg-2</p>"
        )
        parsed = ic.parse_plane_description(desc)
        self.assertEqual(len(parsed["asks"]), 3)
        self.assertEqual(parsed["asks"][0]["excerpt"], "Why do we only have 10?")
        self.assertEqual(parsed["asks"][0]["date_hint"], "24 Dec")
        self.assertEqual(parsed["asks"][1]["ptrs"], [("main-1", "msg-1")])
        self.assertEqual(parsed["asks"][2]["ptrs"], [("main-1", "msg-2")])
        self.assertEqual(parsed["answered"], [{"part": "small models check", "answer": "Small models caught 8 of 10."}])

    def test_is_owner_question_rejects_directives_and_url_query_marks(self):
        self.assertTrue(ic.is_owner_question("why is this so hard and has this been tried yet?"))
        self.assertTrue(ic.is_owner_question("also why are we still burning Claude so fast"))
        self.assertFalse(ic.is_owner_question("for instance, https://example.com/status/123?s=19"))
        self.assertFalse(ic.is_owner_question("never say it is only an intention. the agent should follow through"))
        self.assertFalse(ic.is_owner_question("start with the phone try first, then build the button"))

    def test_build_board_context_puts_open_first_and_blocks_cross_topic_bleed(self):
        plane_entry = {
            "name": "Claims nobody tested are caught",
            "description_html": (
                "<p>stop unproven claims from reaching me</p>"
                "<p>Said: t3:main-1/m-first</p>"
                "<p>why is this so hard and has this been tried?</p>"
                "<p>Said: t3:main-1/m-multi</p>"
                "<p>is the second reader live yet?</p>"
                "<p>Said: t3:main-1/m-open</p>"
            ),
            "comments": [],
        }
        t3_msgs = {
            "m-first": {"created_at": "2026-12-26T01:00:00Z", "text": "stop unproven claims"},
            "m-multi": {"created_at": "2026-12-26T02:00:00Z", "text": "claims question + unrelated token spend"},
            "m-open": {"created_at": "2026-12-26T03:00:00Z", "text": "is the second reader live yet?"},
        }
        unread_items = [
            # Unrelated topic sharing the same asked_message_id (m-multi) MUST NOT attach to AGENT-725
            {
                "id": "m-0001",
                "title": "Routine 20-minute updates",
                "request": "Asked about 20-minute update cadence",
                "result": "Routine updates now arrive every 20 minutes.",
                "asked_at": "2026-12-26T02:00:00Z",
                "asked_message_id": "m-multi",
                "updated_at": "2026-12-26T02:05:00Z",
                "status": "unread",
            },
            # Linked Q&A item on AGENT-725
            {
                "id": "m-0002",
                "title": "Claim-judging idea tried before?",
                "request": "Asked why claim judging is hard and if it was tried",
                "result": "Small models caught 87 of 96 bad claims.",
                "asked_at": "2026-12-26T02:00:00Z",
                "asked_message_id": "m-multi",
                "updated_at": "2026-12-26T02:10:00Z",
                "status": "seen",
            },
        ]
        links_map = {"m-0002": {"board_items": ["AGENT-725"], "open_question": False}}
        ctx = ic.build_board_context("AGENT-725", plane_entry, t3_msgs, unread_items, links_map, [])
        block = ic.format_context_block([ctx])
        # Open question MUST come BEFORE answered question!
        open_idx = next(i for i, l in enumerate(block) if "[OPEN — no answer yet]" in l)
        ans_idx = next(i for i, l in enumerate(block) if "Small models caught 87 of 96" in l)
        self.assertLess(open_idx, ans_idx)
        joined = "\n".join(block)
        self.assertNotIn("20 minutes", joined)

    def test_citation_and_numbered_followups_no_sibling_bleed(self):
        asst_text = (
            "## 5. Server plan\n"
            "Look at https://shartifacts.example.test/view/serverplan1 for the plan.\n\n"
            "## 9. Stop made-up claims\n"
            "Second reader catches 17 of 29 wrong statements.\n"
        )
        asst_by_id = {"asst-1": {"message_id": "asst-1", "created_at": "2026-12-27T06:31:00Z", "text": asst_text}}
        q_enc = quote_plus("Second reader catches 17 of 29 wrong statements.")
        owner_msgs = [
            {
                "message_id": "u-1",
                "created_at": "2026-12-27T06:33:00Z",
                "text": (
                    f"[Assistant quote](t3-citation://v1/env/main/asst-1?text={q_enc}&start={asst_text.index('Second reader')}) "
                    "where is my answer on small models?\n"
                    "9 why did you drop my earlier context?"
                ),
            }
        ]
        url_to_keys = {"https://shartifacts.example.test/view/serverplan1": ["AGENT-591"]}
        followups = ic.extract_chat_followups(
            owner_msgs, asst_by_id, "2026-12-27T06:30:00Z", {5: ["AGENT-591"], 9: ["AGENT-725"]}, url_to_keys
        )
        self.assertIn("AGENT-725", followups)
        self.assertNotIn("AGENT-591", followups)
        self.assertIn("where is my answer", followups["AGENT-725"][0]["question"])

    def test_strip_note_tags(self):
        clean, keys, ptrs = ic.strip_note_tags("Backup runs at 11 pm now. [AGENT-700] [t3:main-1/msg-9]")
        self.assertEqual(clean, "Backup runs at 11 pm now.")
        self.assertEqual(keys, ["AGENT-700"])
        self.assertEqual(ptrs, [("main-1", "msg-9")])

    def test_reply_as_first_ask_and_nested_quotes(self):
        # 1. Nested quotes (AGENT-578) & trailing prose after quote (AGENT-636)
        p578 = ic.parse_plane_description(
            '<p>Michael, 5 December 2026, 01:23Z: "we\'ll migrate the agent-steward to be called the "homelab steward" that manages all things homelab".</p>'
        )
        self.assertEqual(p578["asks"][0]["excerpt"], 'we\'ll migrate the agent-steward to be called the "homelab steward" that manages all things homelab')
        p636 = ic.parse_plane_description(
            '<p>Michael, 24 December 2026, in Main: "did I have a plane item to automate starting my Nissan ariya?" There was none, so this one holds it.</p>'
        )
        self.assertEqual(p636["asks"][0]["excerpt"], "did I have a plane item to automate starting my Nissan ariya?")

        # 2. Explicit (on ...) hint on legacy reply (AGENT-639 / AGENT-581)
        p639 = ic.parse_plane_description(
            '<p>Michael\'s words (2026-12-25T01:01:00Z, Main m-639): "yes" (on switching off the old Amazon backup key).</p>'
        )
        ctx639 = ic.build_board_context(
            "AGENT-639",
            {"name": "Switch off old AWS backup user", "description_html": '<p>Michael\'s words (2026-12-25T01:01:00Z, Main m-639): "yes" (on switching off the old Amazon backup key).</p>'},
            {"m-639": {"created_at": "2026-12-25T01:01:00Z", "text": "yes", "is_owner": True}},
            [], {}, [],
        )
        self.assertEqual(ctx639["first_ask"]["replied_to"], "switching off the old Amazon backup key")

        # 3. Numbered reply resolving item 10 from preceding assistant catch-up (AGENT-721)
        ctx721 = ic.build_board_context(
            "AGENT-721",
            {"name": "Mask camera clock text", "description_html": "<p>10 LOL if this is true, yes ignore the clock</p><p>Said: t3:main-1/m-721</p>"},
            {"m-721": {"created_at": "2026-12-26T17:04:16Z", "text": "10 LOL if this is true, yes ignore the clock", "is_owner": True}},
            [], {}, [],
            prev_asst_by_msg={"m-721": ["**10. Let the cameras ignore their on-screen clock?** It counts as movement and the GPU hit 97 C."]},
        )
        self.assertIn("Let the cameras ignore their on-screen clock?", ctx721["first_ask"]["replied_to"])

        # 4. Unlinked question with Main replies after -> "[not linked, judge from these]", NEVER false "[OPEN — no answer yet]"
        ctx_unlinked = ic.build_board_context(
            "AGENT-713",
            {
                "name": "Allowances last until renew",
                "description_html": (
                    "<p>make our allowances last until they renew</p><p>Said: t3:main-1/m-first</p>"
                    "<p>also why are we still burning the claude and gemini subs so fast</p><p>Said: t3:main-1/m-burn</p>"
                ),
            },
            {
                "m-first": {"created_at": "2026-12-26T01:00:00Z", "text": "make our allowances last until they renew", "is_owner": True},
                "m-burn": {"created_at": "2026-12-27T06:30:29Z", "text": "also why are we still burning the claude and gemini subs so fast", "is_owner": True},
            },
            [], {}, [],
            next_asst_by_msg={
                "m-burn": [
                    {"created_at": "2026-12-27T06:33:33Z", "text": "# Why Claude and Gemini burn so fast\nIt's mostly reviews and coordination, not new jobs."},
                    {"created_at": "2026-12-27T06:49:31Z", "text": "Here's the answer on why Claude burns so fast: code reviews decide it."},
                ]
            },
        )
        block = "\n".join(ic.format_context_block([ctx_unlinked]))
        self.assertIn("[not linked, judge from these]", block)
        self.assertIn("mostly reviews and coordination", block)
        self.assertNotIn("[OPEN — no answer yet]", block)

        # 5. Relayed ask (not owner's own typed words) labeled "Relayed ask"
        relayed = ic.build_direct_ptr_context(
            [("main-1", "m-relay")],
            {"m-relay": {"created_at": "2026-12-25T10:00:00Z", "text": "From Michael: Please share the homelab plan", "is_owner": False}},
        )
        rel_block = "\n".join(ic.format_context_block([relayed]))
        self.assertIn("Relayed ask", rel_block)
        self.assertNotIn("First ask", rel_block)

    def test_pr_refs_with_space_and_multiple_numbers(self):
        self.assertEqual(ic.extract_pr_refs("land cartwmic/dotfiles #2963 running"), [("cartwmic/dotfiles", 2963)])
        self.assertEqual(ic.extract_pr_refs("cartwmic/dotfiles#2963"), [("cartwmic/dotfiles", 2963)])
        self.assertEqual(
            ic.extract_pr_refs("cartwmic/dotfiles #2963, #2964, at the step land"),
            [("cartwmic/dotfiles", 2963), ("cartwmic/dotfiles", 2964)],
        )

    def test_multiple_excerpts_same_pointer_multiple_updates_long_question_and_strict_elsewhere(self):
        long_q = (
            "Before we dive into another experiment with small models, let's be clear about the core architecture "
            "we want here so we stop wasting compute and token budget across every single catch-up and report we generate. "
            "Every claim must be verified before it reaches me with zero excuses or shortcuts. "
            "Wait, why is this so hard and has splitting claim extraction from checking been tried yet?"
        )
        self.assertGreater(len(long_q), 380)
        desc = (
            "<p>stop unproven claims from reaching me</p><p>Said: t3:main-1/m-1</p>"
            "<p>move work between providers when allowance is tight</p><p>Said: t3:main-1/m-2, t3:main-1/m-2b</p>"
            "<p>also prioritize trust jobs first</p><p>Said: t3:main-1/m-2</p>"
            f"<p>{long_q}</p><p>Said: t3:main-1/m-3</p>"
            "<p>Elsewhere: small models check => answered: Small models caught 8 of 10.</p>"
            "<p>why is the check still burning claude tokens?</p><p>Said: t3:main-1/m-4</p>"
        )
        t3_msgs = {
            "m-1": {"created_at": "2026-12-24T01:00:00Z", "text": "stop unproven claims", "is_owner": True},
            "m-2": {"created_at": "2026-12-25T01:00:00Z", "text": "move work + prioritize", "is_owner": True},
            "m-2b": {"created_at": "2026-12-26T01:00:00Z", "text": "follow up", "is_owner": True},
            "m-3": {"created_at": "2026-12-26T05:00:00Z", "text": long_q, "is_owner": True},
            "m-4": {"created_at": "2026-12-26T06:00:00Z", "text": "why is the check still burning claude tokens?", "is_owner": True},
        }
        ctx = ic.build_board_context("AGENT-725", {"name": "Claims check", "description_html": desc}, t3_msgs, [], {}, [])
        # Both directives sharing m-2 survived (not dropped by seen_ptrs or later_directives[-1])
        self.assertEqual(len(ctx["ask_updates"]), 2)
        self.assertIn("move work between providers", ctx["ask_updates"][0]["text"])
        self.assertIn("25 Dec, 26 Dec", ctx["ask_updates"][0]["date"])
        self.assertIn("prioritize trust jobs first", ctx["ask_updates"][1]["text"])
        # Long 393-char question beyond char 303 was NOT clipped before is_owner_question
        qs_text = [q["question"] for q in ctx["qa"]]
        self.assertTrue(any("has splitting claim extraction" in q for q in qs_text), qs_text)
        # "check" alone must NOT false-match "Elsewhere: small models check => answered: ..."
        q4 = next(q for q in ctx["qa"] if "burning claude tokens" in q["question"])
        self.assertIsNone(q4["answer"])
        self.assertTrue(q4["open"])

    def test_inline_keeps_all_board_items_all_qa_and_first_ask_answer(self):
        ctxs = []
        for idx, k in enumerate(("AGENT-1", "AGENT-2", "AGENT-3"), 1):
            ctxs.append({
                "key": k,
                "title": f"Item {idx}",
                "missing_plane": False,
                "first_ask": {"date": "25 Dec", "text": f"why is item {idx} slow?", "answer": f"Root cause {idx} fixed."},
                "ask_updates": [{"date": "26 Dec", "text": f"update {idx}a"}, {"date": "27 Dec", "text": f"update {idx}b"}],
                "qa": [
                    {"date": "25 Dec", "question": f"q{idx}-1?", "answer": f"ans{idx}-1", "open": False, "unlinked": False},
                    {"date": "26 Dec", "question": f"q{idx}-2?", "answer": f"ans{idx}-2", "open": False, "unlinked": False},
                    {"date": "27 Dec", "question": f"q{idx}-3?", "answer": f"ans{idx}-3", "open": False, "unlinked": False},
                ],
            })
        inline = ic.format_context_inline(ctxs)
        for k in ("AGENT-1", "AGENT-2", "AGENT-3"):
            self.assertIn(f"({k})", inline)
        for q_tag in ("ans1-1", "ans1-2", "ans1-3", "Root cause 1 fixed.", "update 1a", "update 1b"):
            self.assertIn(q_tag, inline)
        self.assertNotIn("earlier)", inline)

    def test_citation_comment_punctuated_number_and_short_quote_boundary(self):
        asst_text = (
            "## 4. Short item\n"
            "Done.\n"
            "## 5. Server plan\n"
            "See https://shartifacts.example.test/view/serverplan1\n"
        )
        asst_by_id = {"asst-1": {"message_id": "asst-1", "created_at": "2026-12-27T06:31:00Z", "text": asst_text}}
        # Short quote "Done." in section 4 must NOT cross into section 5's serverplan1 URL!
        keys_short = ic.resolve_citation_section(
            asst_text, "Done.", None, {4: ["AGENT-400"], 5: ["AGENT-591"]},
            {"https://shartifacts.example.test/view/serverplan1": ["AGENT-591"]}, use_shot_numbers=True,
        )
        self.assertEqual(keys_short, ["AGENT-400"])
        # Blank line between heading and quoted paragraph MUST still resolve enclosing heading!
        asst_blank = "## 9. Stop made-up claims\n\nIntro paragraph.\n\nSecond reader scored 17 of 29.\n"
        h_line, h_num, _ = ic.find_citation_heading(asst_blank, "Second reader scored 17 of 29.", None)
        self.assertEqual(h_line, "## 9. Stop made-up claims")
        self.assertEqual(h_num, 9)
        self.assertEqual(
            ic.resolve_citation_section(asst_blank, "Second reader scored 17 of 29.", None, {9: ["AGENT-725"]}, {}, use_shot_numbers=True),
            ["AGENT-725"],
        )
        # Question inside citation `comment=` AND punctuated numbered reply "5: ..."
        owner_msgs = [{
            "message_id": "u-c1",
            "created_at": "2026-12-27T06:33:00Z",
            "text": (
                f"[Assistant quote](t3-citation://v1/env/main/asst-1?text=Done.&comment={quote_plus('is this live yet?')})\n"
                "5: when does the server plan ship?"
            ),
        }]
        fus = ic.extract_chat_followups(
            owner_msgs, asst_by_id, "2026-12-27T06:30:00Z", {4: ["AGENT-400"], 5: ["AGENT-591"]}, {}
        )
        self.assertIn("AGENT-400", fus)
        self.assertIn("is this live yet?", fus["AGENT-400"][0]["question"])
        # 2-astra-9: numbered reply "5: ..." on next line MUST NOT bleed into quoted AGENT-400!
        self.assertNotIn("server plan", fus["AGENT-400"][0]["question"])
        self.assertIn("AGENT-591", fus)
        self.assertIn("when does the server plan ship?", fus["AGENT-591"][0]["question"])

    def test_round2_opus_fixes_owner_only_unlinked_multi_item_followups_late_question_and_long_legacy_meta(self):
        # 1. 2-opus-1: unlinked unread item with agent asked_message_id -> writer-only none on record (NEVER quote summary!)
        it_agent = {
            "id": "m-0312", "title": "OpenRouter credit", "request": "Asked how much OpenRouter credit is left",
            "result": "Balance is $10.81.", "asked_at": "2026-12-26T10:00:00Z", "asked_message_id": "msg-agent",
        }
        t3_mix = {
            "msg-agent": {"created_at": "2026-12-26T10:00:00Z", "text": "One question for you alone, about OpenRouter", "is_owner": False},
            "msg-owner": {"created_at": "2026-12-25T10:00:00Z", "text": "how much OpenRouter credit is left?", "is_owner": True},
        }
        self.assertIn("none on record", ic._format_unlinked_unread_context(it_agent, t3_mix, False))
        it_owner = {**it_agent, "asked_message_id": "msg-owner"}
        out_owner = ic._format_unlinked_unread_context(it_owner, t3_mix, False)
        self.assertIn('First ask (25 Dec): "how much OpenRouter credit is left?"', out_owner)

        # 2. 2-opus-2: multi-item follow-up in ONE message persists distinct questions per board item (never overwrites!)
        owner_multi = [{
            "message_id": "u-multi-9-12",
            "created_at": "2026-12-27T06:35:00Z",
            "text": "9 where is my context?\n12 why is this slow?\n9 also is the second reader live?",
        }]
        fus = ic.extract_chat_followups(
            owner_multi, {}, "2026-12-27T06:30:00Z", {9: ["AGENT-725"], 12: ["AGENT-713"]}, {}
        )
        self.assertEqual(len(fus["AGENT-725"]), 2)
        self.assertEqual(len(fus["AGENT-713"]), 1)
        self.assertIn("why is this slow?", fus["AGENT-713"][0]["question"])
        with tempfile.TemporaryDirectory() as td:
            st_p = Path(td) / "unread-results.json"
            self.assertIsNone(ic.persist_chat_followups(st_p, fus))
            _, _, loaded_fu, errs = ic.load_unread_store_and_links(st_p)
            self.assertEqual(errs, [])
            self.assertEqual(len(loaded_fu), 3)
            by_bk = {}
            for rec in loaded_fu.values():
                by_bk.setdefault(rec["board_key"], []).append(rec["question"])
            self.assertIn("why is this slow?", by_bk["AGENT-713"][0])
            self.assertEqual(len(by_bk["AGENT-725"]), 2)

        # 3. 2-opus-3: clip_keep_question preserves late question sentence in an 800-char message
        long_msg = ("Background context about unrelated items and systems. " * 12) + "Why are review rounds still repeating?"
        self.assertGreater(len(long_msg), 600)
        clipped = ic.clip_keep_question(long_msg, 260)
        self.assertIn("Why are review rounds still repeating?", clipped)

        # 4. 2-opus-4: long legacy owner metadata (>60 chars) + agent prose before Said: filtered out
        desc_658 = (
            '<p>Michael, 25 December 2026, 08:05Z (message 03804a63-2479-449c-9d8d-7082da449739): "write everything in blood by default"</p>'
            '<p>Finished when</p>'
            '<p>New programs are written in Blood by default. Where one is not, the reason is named.</p>'
            '<p>Limits</p>'
            '<p>Nothing in Blood on the work computer.</p>'
            '<p>why maintain 2 versions?</p>'
            '<p>Said: t3:main-1/m-2ver</p>'
        )
        t3_658 = {
            "03804a63-2479-449c-9d8d-7082da449739": {"created_at": "2026-12-25T08:05:00Z", "text": "write everything in blood by default", "is_owner": True},
            "m-2ver": {"created_at": "2026-12-25T20:00:00Z", "text": ("long intro " * 25) + "why maintain 2 versions?", "is_owner": True},
        }
        ctx_658 = ic.build_board_context("AGENT-658", {"name": "Blood by default", "description_html": desc_658}, t3_658, [], {}, [])
        self.assertEqual(ctx_658["first_ask"]["text"], "write everything in blood by default")
        self.assertEqual(len(ctx_658["qa"]), 1)
        self.assertEqual(ctx_658["qa"][0]["question"], "why maintain 2 versions?")
        self.assertNotIn("New programs are written in Blood", "\n".join(ic.format_context_block([ctx_658])))

    def test_round2_astra_fixes_chronological_order_zero_overlap_open_strict_elsewhere_and_specific_answer(self):
        # 2-astra-16: earlier message added later to board MUST still become First ask (chronological by T3 timestamp)
        desc_order = (
            "<p>keep everything until I say seen</p><p>Said: t3:main-1/m-26</p>"
            "<p>include unanswered questions too</p><p>Said: t3:main-1/m-25</p>"
        )
        t3_order = {
            "m-26": {"created_at": "2026-12-26T08:00:00Z", "text": "keep everything until I say seen", "is_owner": True},
            "m-25": {"created_at": "2026-12-25T08:00:00Z", "text": "include unanswered questions too", "is_owner": True},
        }
        ctx_ord = ic.build_board_context("AGENT-717", {"name": "Keep results until seen", "description_html": desc_order}, t3_order, [], {}, [])
        self.assertIn("include unanswered questions too", ctx_ord["first_ask"]["text"])
        self.assertEqual(ctx_ord["first_ask"]["date"], "25 Dec")
        self.assertIn("keep everything until I say seen", ctx_ord["ask_updates"][0]["text"])

        # 2-astra-3: zero-overlap unrelated Main reply MUST NOT clear [OPEN — no answer yet]
        ctx_open = ic.build_board_context(
            "AGENT-636",
            {
                "name": "Voice reading on Android",
                "description_html": "<p>read pages aloud on phone</p><p>Said: t3:main-1/m-1</p><p>does voice reading work offline?</p><p>Said: t3:main-1/m-q</p>",
            },
            {
                "m-1": {"created_at": "2026-12-25T01:00:00Z", "text": "read pages aloud on phone", "is_owner": True},
                "m-q": {"created_at": "2026-12-26T01:00:00Z", "text": "does voice reading work offline?", "is_owner": True},
            },
            [], {}, [],
            next_asst_by_msg={"m-q": [{"created_at": "2026-12-26T01:05:00Z", "text": "Please send photos of the server rack cables."}]},
        )
        self.assertTrue(ctx_open["qa"][0]["open"])
        self.assertFalse(ctx_open["qa"][0]["unlinked"])

        # 2-astra-2: short 1-word Elsewhere: part MUST NOT match an unrelated question
        ctx_short_part = ic.build_board_context(
            "AGENT-700",
            {
                "name": "Audit tool",
                "description_html": (
                    "<p>build audit tool</p><p>Said: t3:main-1/m-1</p>"
                    "<p>Elsewhere: check => answered: The check passed.</p>"
                    "<p>why did the second check fail on mac?</p><p>Said: t3:main-1/m-2</p>"
                ),
            },
            {
                "m-1": {"created_at": "2026-12-25T01:00:00Z", "text": "build audit tool", "is_owner": True},
                "m-2": {"created_at": "2026-12-26T01:00:00Z", "text": "why did the second check fail on mac?", "is_owner": True},
            },
            [], {}, [],
        )
        self.assertIsNone(ctx_short_part["qa"][0]["answer"])
        self.assertTrue(ctx_short_part["qa"][0]["open"])

        # 2-astra-1: multi-subject message picks claims answer (m-0266), NOT hourly checks correction (m-0265)
        ctx_725 = ic.build_board_context(
            "AGENT-725",
            {
                "name": "Claims nobody tested are caught",
                "description_html": "<p>where is small models for hourly checks and same thing for unproven claims?</p><p>Said: t3:main-1/m-both</p>",
            },
            {"m-both": {"created_at": "2026-12-26T01:00:00Z", "text": "hourly checks and unproven claims?", "is_owner": True}},
            [
                {
                    "id": "m-0265", "title": "Hourly checks cost estimate", "request": "Asked about hourly checks cost",
                    "result": "Hourly estimate $62 down to $39 does not hold.", "asked_message_id": "m-both",
                    "updated_at": "2026-12-26T02:05:00Z",
                },
                {
                    "id": "m-0266", "title": "Unproven claims small model test", "request": "Asked where unproven claims small models stand",
                    "result": "Small models caught 87 of 96 unproven claims.", "asked_message_id": "m-both",
                    "updated_at": "2026-12-26T02:00:00Z",
                },
            ],
            {}, [],
        )
        self.assertIn("87 of 96 unproven claims", ctx_725["first_ask"].get("answer") or "")
        self.assertNotIn("$62 down to $39", ctx_725["first_ask"].get("answer") or "")

    def test_plane_429_stops_fetching_and_bulk_recency_list_preserves_newest(self):
        items = {
            f"AGENT-{i}": {
                "id": f"id-{i}", "project": "proj-agent", "sequence_id": i,
                "name": f"Task {i}", "updated_at": f"2026-12-{1 + (i % 27):02d}T{i % 24:02d}:00:00Z",
                "description_html": f"<p>ask for {i}</p><p>Said: t3:main-1/m-{i}</p>",
            }
            for i in range(650, 740)
        }
        # Make AGENT-739 strictly newest
        items["AGENT-739"]["updated_at"] = "2026-12-27T23:59:59Z"
        with tempfile.TemporaryDirectory() as td:
            cache_path = Path(td) / "plane-context-cache.json"
            srv = FakePlaneServer(items=items)
            old_env = {k: os.environ.get(k) for k in ("PLANE_BASE_URL", "PLANE_API_KEY", "FLEET_VIEW_PLANE_CONTEXT")}
            try:
                os.environ["PLANE_BASE_URL"] = srv.base_url
                os.environ["PLANE_API_KEY"] = "test-key"
                os.environ["FLEET_VIEW_PLANE_CONTEXT"] = "1"
                pre = ic.fetch_plane_index(cache_path)
                self.assertIsNone(pre["error"])
                # Single bulk request populated cache["items"] AND newest-first list active_titles!
                saved, err = ic.load_plane_cache(cache_path)
                self.assertIsNone(err)
                self.assertIsInstance(saved["active_titles"], list)
                self.assertEqual(saved["active_titles"][0]["key"], "AGENT-739")
                # sync_plane_items needs ZERO /work-items/ calls for all 90 AGENT items!
                srv.calls.clear()
                got, serr = ic.sync_plane_items({"AGENT-739", "AGENT-700"}, cache_path, prefetched=pre)
                self.assertIsNone(serr)
                self.assertIn("AGENT-739", got)
                self.assertEqual([c for c in srv.calls if "/work-items/" in c], [])
            finally:
                srv.close()
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

            # HTTP 429 on index reports rate-limit error and prevents cascading /work-items/ calls
            srv429 = FakePlaneServer(items=items, force_status=429)
            try:
                os.environ["PLANE_BASE_URL"] = srv429.base_url
                os.environ["PLANE_API_KEY"] = "test-key"
                os.environ["FLEET_VIEW_PLANE_CONTEXT"] = "1"
                pre429 = ic.fetch_plane_index(Path(td) / "cache429.json")
                self.assertTrue(pre429["rate_limited"])
                self.assertIn("429", pre429["error"])
                srv429.calls.clear()
                _, serr2 = ic.sync_plane_items({"AGENT-739"}, Path(td) / "cache429.json", prefetched=pre429)
                self.assertIn("429", serr2)
                self.assertEqual(srv429.calls, [])
            finally:
                srv429.close()
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v


class FleetViewOwnerContextIntegrationTests(unittest.TestCase):
    def test_fleet_view_prints_context_across_all_sections_persists_followups_and_surfaces_errors(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            state_dir = tmp / "state"
            state_dir.mkdir(parents=True)
            coord_dir = tmp / "coord"
            coord_dir.mkdir(parents=True)
            db_path = tmp / "statev2.sqlite"
            (tmp / "environment-id").write_text("env-test-1\n", encoding="utf-8")
            con = sf.make_db(db_path)
            sf.add_thread(con, "main-1", "p-hq", "Main", "prov-1", "2026-12-27T06:00:00Z", created_by="user")
            # Thread title intentionally omits AGENT-725 (resolved via linked PR #42!) so section assertion proves real context (2-astra-14)
            sf.add_thread(
                con, "lead-725", "p-dot", "Claims check", "prov-1", "2026-12-27T06:00:00Z",
                run_status="running", prs=[sf.pr_obj("cartwmic/dotfiles", 42)],
            )
            # Active running job AND paused job referencing PR #42 with space before '#' (`cartwmic/dotfiles #42`)
            sf.add_workflow(
                con, "run-land-42", "land", "land cartwmic/dotfiles #42", "running", "2026-12-27T05:30:00Z",
                asked={"repo": "cartwmic/dotfiles", "prs": [42]},
            )
            sf.add_workflow(
                con, "run-rev-42", "review", "review cartwmic/dotfiles #42", "paused", "2026-12-27T05:20:00Z",
                asked={"repo": "cartwmic/dotfiles", "prs": [42]},
            )
            for mid, ts, txt in [
                ("msg-ask-1", "2026-12-26T01:00:00Z", "stop made-up claims from reaching me"),
                ("msg-q-open", "2026-12-27T04:00:00Z", "is the small model tested on full history yet?"),
                ("msg-q-ans", "2026-12-26T18:00:00Z", "why weren't we using the newest decision models?"),
                ("msg-doc-ask", "2026-12-25T10:00:00Z", "compare TextFold alternatives for phone reading"),
            ]:
                con.execute(
                    "INSERT INTO fixture_rows VALUES ('message', ?)",
                    (json.dumps({
                        "message_id": mid, "thread_id": "main-1", "role": "user", "created_at": ts,
                        "payload_json": json.dumps({"createdBy": "user", "text": txt}),
                    }),),
                )
            con.commit()
            con.close()

            # Refused merge referencing PR #99 (NOT in opened or merged — resolved via `gh pr view` fallback!)
            (coord_dir / "actions.jsonl").write_text(json.dumps({
                "stage": "result",
                "ts": "2026-12-27T05:10:00Z",
                "action": "land",
                "outcome": "refused",
                "repo": "cartwmic/dotfiles",
                "prs": [99],
                "failed_stage": "review",
                "reason": "One serious finding remains.",
            }) + "\n", encoding="utf-8")

            # Fake open-items binary returning 2 cards: one linked to AGENT-725, one with no board item
            open_items_bin = tmp / "fake-open-items"
            open_items_bin.write_text(
                "#!/usr/bin/env python3\nimport json\n"
                "print(json.dumps([\n"
                "  {'kind':'card','key':'c1:decision','card_key':'claims-20261227','runId':'r-claims','name':'decision',"
                "   'item':'AGENT-725','question':'Switch on the second reader for claims?','recommendation':'Yes: stops 17 of 29.',"
                "   'choices':[{'value':'yes'},{'value':'no'}],'askedAt':'2026-12-27T05:00:00Z','mover':'owner'},\n"
                "  {'kind':'card','key':'c2:decision','card_key':'freezer-20261224','runId':'r-freezer','name':'decision',"
                "   'question':'Replace the freezer battery?','recommendation':'Yes: silent since Dec 2.',"
                "   'choices':[{'value':'yes'}],'askedAt':'2026-12-25T05:00:00Z','mover':'owner'}\n"
                "]))\n"
            )
            open_items_bin.chmod(0o755)

            # Fake gh binary returning open PR (#42), merged PR (#41), AND `gh pr view 99` for refused merge PR #99
            gh_dir = tmp / "bin"
            gh_dir.mkdir()
            gh_bin = gh_dir / "gh"
            gh_bin.write_text(
                "#!/usr/bin/env python3\nimport json, sys\n"
                "if len(sys.argv) >= 4 and sys.argv[1] == 'pr' and sys.argv[2] == 'view' and sys.argv[3] == '99':\n"
                "  print(json.dumps({'title':'Older PR 99','body':'Plane: AGENT-725'}))\n"
                "elif '--state' in sys.argv:\n"
                "  print(json.dumps([{'number':42,'title':'Second reader','repository':{'name':'dotfiles','nameWithOwner':'cartwmic/dotfiles'},"
                "   'body':'Plane: AGENT-725\\nNew for you: second reader live.','isDraft':False}]))\n"
                "elif '--merged' in sys.argv:\n"
                "  print(json.dumps([{'number':41,'title':'Claims harness','repository':{'name':'dotfiles','nameWithOwner':'cartwmic/dotfiles'},"
                "   'body':'Plane: AGENT-725\\nNew for you: claims harness landed.','closedAt':'2026-12-27T03:00:00Z'}]))\n"
                "else:\n"
                "  print('[]')\n"
            )
            gh_bin.chmod(0o755)

            # STATE.md with one tagged note and one untagged note
            state_md = tmp / "STATE.md"
            state_md.write_text(
                "# Coordinator State\n## Unsent FYIs\n"
                "- Second reader scored 17 of 29 in replay. [AGENT-725]\n"
                "- Backup moved to 11 pm.\n"
            )

            # Unread results store with:
            # - m-0001 (unread, shares msg-q-ans Said: pointer with AGENT-725 -> auto reverse-linked!)
            # - m-0002 (unread older doc with NO board item -> prints actual request + date!)
            # - m-0003 (older unread answer folded into subject "Allowances" -> enriched under folded line!)
            ur_path = state_dir / "unread-results.json"
            ur_path.write_text(json.dumps({
                "version": 1, "seq": 3, "cursors": {}, "items": [
                    {
                        "id": "m-0001", "subject": "Change workflow", "kind": "answer",
                        "title": "Newest decision models", "request": "Asked why we did not use newest decision models",
                        "result": "Gemini Decision 2 plus Guardian is best value at $1.37 per 1,000.",
                        "links": [], "asked_at": "2026-12-26T18:00:00Z", "asked_message_id": "msg-q-ans",
                        "updated_at": "2026-12-27T05:30:00Z", "recorded_at": "2026-12-27T05:30:00Z",
                        "source_message_id": "asst-ans", "in_backlog": False, "status": "unread",
                        "seen_at": None, "seen_version_at": None, "seen_message_id": None, "seen_how": None, "restored_at": None,
                    },
                    {
                        "id": "m-0002", "subject": "Reading reviews", "kind": "doc",
                        "title": "TextFold alternatives", "request": "Asked to compare TextFold alternatives for phone reading",
                        "result": "Keep TextFold; nothing older folds text the same way.",
                        "links": ["https://shartifacts.internal.cartwmic.com/view/textfold1"],
                        "asked_at": "2026-12-25T10:00:00Z", "asked_message_id": "msg-doc-ask",
                        "updated_at": "2026-12-25T10:15:00Z", "recorded_at": "2026-12-25T10:15:00Z",
                        "source_message_id": "asst-doc", "in_backlog": False, "status": "unread",
                        "seen_at": None, "seen_version_at": None, "seen_message_id": None, "seen_how": None, "restored_at": None,
                    },
                    {
                        "id": "m-0003", "subject": "Allowances", "kind": "answer",
                        "title": "Weekly burn rate", "request": "Asked how fast weekly Codex allowance burns",
                        "result": "About 0.5% per hour during idle hours.",
                        "links": [], "asked_at": "2026-12-24T10:00:00Z", "asked_message_id": "msg-old-allow",
                        "updated_at": "2026-12-24T10:05:00Z", "recorded_at": "2026-12-24T10:05:00Z",
                        "source_message_id": "asst-old-allow", "in_backlog": False, "status": "unread",
                        "seen_at": None, "seen_version_at": None, "seen_message_id": None, "seen_how": None, "restored_at": None,
                    },
                ]
            }))

            fake_plane = FakePlaneServer(items={
                "AGENT-725": {
                    "id": "issue-725", "project": "proj-agent", "sequence_id": 725,
                    "name": "Claims nobody tested are caught",
                    "updated_at": "2026-12-27T04:05:00Z",
                    "description_html": (
                        "<p>stop made-up claims from reaching me</p>"
                        "<p>Said: t3:main-1/msg-ask-1</p>"
                        "<p>why weren't we using the newest decision models?</p>"
                        "<p>Said: t3:main-1/msg-q-ans</p>"
                        "<p>is the small model tested on full history yet?</p>"
                        "<p>Said: t3:main-1/msg-q-open</p>"
                    ),
                }
            })
            try:
                env = {
                    **os.environ,
                    "HOME": str(tmp),
                    "PATH": f"{gh_dir}:{os.environ.get('PATH', '')}",
                    "T3CODE_THREAD_ID": "main-1",
                    "FLEET_VIEW_STATE": str(state_dir),
                    "FLEET_VIEW_COORDINATOR_DIR": str(coord_dir),
                    "FLEET_VIEW_T3_DB": str(db_path),
                    "FLEET_VIEW_OPEN_ITEMS": str(open_items_bin),
                    "FLEET_VIEW_STATE_MD": str(state_md),
                    "FLEET_VIEW_NOW": "2026-12-27T06:00:00Z",
                    "FLEET_VIEW_UNREAD_SYNC": "0",
                    "BLOOD_EXEC": str(ROOT / "dot_local/bin/executable_blood-exec"),
                    "FLEET_VIEW_UNREAD_RESULTS": str(ROOT / "dot_local/bin/executable_unread-results"),
                    "UNREAD_RESULTS_PY": str(ROOT / "dot_local/share/agent-harness/workflow_clients/unread_results.py"),
                    "UNREAD_RESULTS_STATE": str(ur_path),
                    "UNREAD_RESULTS_LOG": str(state_dir / "unread-results.jsonl"),
                    "PLANE_BASE_URL": fake_plane.base_url,
                    "PLANE_API_KEY": "test-key",
                }
                # Run 1 (cold cache, saving shot so check-ins/main-1.json is written)
                r1 = subprocess.run([sys.executable, str(FLEET_VIEW), "--since", "2026-12-26T20:00:00Z"], capture_output=True, text=True, env=env, check=False)
                self.assertEqual(r1.returncode, 0, r1.stderr)
                out1 = r1.stdout

                def section(text: str, heading: str) -> str:
                    marker = f"\n# {heading}"
                    start = text.index(marker)
                    nxt = text.find("\n# ", start + len(marker))
                    return text[start:nxt] if nxt >= 0 else text[start:]

                # 1. Waits for the owner: linked card + open-before-answered + unlinked card writer-only note
                waits_sec = section(out1, "Waits for the owner")
                self.assertIn("Owner context (AGENT-725):", waits_sec)
                self.assertIn("stop made-up claims from reaching me", waits_sec)
                self.assertLess(waits_sec.index("[OPEN — no answer yet]"), waits_sec.index("Gemini Decision 2 plus Guardian"))
                self.assertIn("Owner context (for writer only — none on record", waits_sec)

                # 2. Unread results: reverse-linked m-0001, unlinked doc m-0002 with owner's real T3 words, AND folded Allowances m-0003!
                unread_sec = section(out1, "Unread results and answers")
                self.assertIn("[m-0001]", unread_sec)
                self.assertIn("(AGENT-725) First ask", unread_sec)
                self.assertIn('First ask (25 Dec): "compare TextFold alternatives for phone reading"', unread_sec)
                self.assertIn("[m-0003] Weekly burn rate", unread_sec)
                self.assertIn("About 0.5% per hour during idle hours", unread_sec)

                # 3. Merged PR, Open PR, Working thread, Active job, Paused job, Refused merge, Coordinator notes ALL carry real ask + Q&A!
                for sec_name in (
                    "Merged since the start of finished work",
                    "Open changes",
                    "Working",
                    "Active jobs",
                    "Questions for agents and paused jobs",
                    "Refused merges",
                    "Notes from the Coordinator",
                ):
                    sec_txt = section(out1, sec_name)
                    self.assertIn("stop made-up claims from reaching me", sec_txt, f"Missing ask in section {sec_name}:\n{sec_txt}")
                    self.assertIn("Gemini Decision 2 plus Guardian", sec_txt, f"Missing Q&A in section {sec_name}:\n{sec_txt}")

                notes_sec = section(out1, "Notes from the Coordinator")
                self.assertIn("- Second reader scored 17 of 29 in replay.", notes_sec)
                self.assertNotIn("in replay. [AGENT-725]", notes_sec)
                self.assertIn("Owner context (for writer only — none on record", notes_sec)

                # Bulk description_html fetch required ZERO /work-items/ calls even on cold cache!
                self.assertEqual([c for c in fake_plane.calls if "/work-items/" in c], [])

                # Add a numbered follow-up after Run 1 ("1. why was this still failing?"):
                # - First, a background `--no-save-shown` read MUST NOT overwrite check-ins/main-1.json (2-astra-11)!
                # - Then Run 2 resolves & persists it; Run 3 overwrites check-ins/main-1.json and MUST STILL show it INSIDE Waits for the owner (2-astra-14)!
                con2 = sqlite3.connect(db_path)
                con2.execute(
                    "INSERT INTO fixture_rows VALUES ('message', ?)",
                    (json.dumps({
                        "message_id": "msg-fu-1", "thread_id": "main-1", "role": "user",
                        "created_at": "2026-12-27T06:05:00Z",
                        "payload_json": json.dumps({"createdBy": "user", "text": "2. why was the second reader still failing?"}),
                    }),),
                )
                con2.commit()
                con2.close()

                shot_before_bg = (state_dir / "check-ins/main-1.json").read_text(encoding="utf-8")
                env_bg = {**env, "FLEET_VIEW_NOW": "2026-12-27T06:07:00Z"}
                r_bg = subprocess.run([sys.executable, str(FLEET_VIEW), "--no-save-shown", "--since", "2026-12-26T20:00:00Z"], capture_output=True, text=True, env=env_bg, check=False)
                self.assertEqual(r_bg.returncode, 0, r_bg.stderr)
                self.assertEqual((state_dir / "check-ins/main-1.json").read_text(encoding="utf-8"), shot_before_bg)

                env2 = {**env, "FLEET_VIEW_NOW": "2026-12-27T06:10:00Z"}
                r2 = subprocess.run([sys.executable, str(FLEET_VIEW), "--since", "2026-12-26T20:00:00Z"], capture_output=True, text=True, env=env2, check=False)
                self.assertEqual(r2.returncode, 0, r2.stderr)
                self.assertIn("why was the second reader still failing?", section(r2.stdout, "Waits for the owner"))

                env3 = {**env, "FLEET_VIEW_NOW": "2026-12-27T06:20:00Z"}
                r3 = subprocess.run([sys.executable, str(FLEET_VIEW), "--since", "2026-12-26T20:00:00Z"], capture_output=True, text=True, env=env3, check=False)
                self.assertEqual(r3.returncode, 0, r3.stderr)
                self.assertIn("why was the second reader still failing?", section(r3.stdout, "Waits for the owner"))

                # Corrupt .links.json MUST surface in "Could not be read:" (never silent empty dict)
                ur_path.with_suffix(".links.json").write_text("{corrupt", encoding="utf-8")
                r4 = subprocess.run([sys.executable, str(FLEET_VIEW), "--no-save-shown", "--since", "2026-12-26T20:00:00Z"], capture_output=True, text=True, env=env3, check=False)
                self.assertEqual(r4.returncode, 0, r4.stderr)
                self.assertIn("Could not be read:", r4.stdout)
                self.assertIn("owner ask context", r4.stdout)
            finally:
                fake_plane.close()


if __name__ == "__main__":
    unittest.main()
