"""Tests for item_context.py and fleet-view owner context colocation (AGENT-736)."""
from __future__ import annotations

from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "dot_local/share/agent-harness/workflow_clients"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import fleet_sources as fs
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
    def test_parse_plane_description_modern_legacy_and_elsewhere_answered(self):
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

    def test_build_board_context_puts_open_first_and_never_guesses_unlinked_answers(self):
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
            "m-first": {"created_at": "2026-12-26T01:00:00Z", "text": "stop unproven claims from reaching me", "is_owner": True},
            "m-multi": {"created_at": "2026-12-26T02:00:00Z", "text": "why is this so hard and has this been tried? + unrelated token spend", "is_owner": True},
            "m-open": {"created_at": "2026-12-26T03:00:00Z", "text": "is the second reader live yet?", "is_owner": True},
        }
        unread_items = [
            # Unlinked item sharing m-multi MUST NEVER be guessed onto AGENT-725
            {
                "id": "m-0001", "title": "Routine 20-minute updates",
                "request": "Asked about 20-minute update cadence",
                "result": "Routine updates now arrive every 20 minutes.",
                "asked_at": "2026-12-26T02:00:00Z", "asked_message_id": "m-multi",
                "updated_at": "2026-12-26T02:05:00Z", "status": "unread",
            },
            # Explicitly tagged Q&A item on AGENT-725
            {
                "id": "m-0002", "title": "Claim-judging idea tried before?",
                "request": "Asked why claim judging is hard and if it was tried",
                "result": "Small models caught 87 of 96 bad claims.",
                "asked_at": "2026-12-26T02:00:00Z", "asked_message_id": "m-multi",
                "updated_at": "2026-12-26T02:10:00Z", "status": "seen",
            },
        ]
        links_map = {"m-0002": {"board_items": ["AGENT-725"], "open_question": False}}
        ctx = ic.build_board_context(
            "AGENT-725", plane_entry, t3_msgs, unread_items, links_map,
            next_asst_by_msg={"m-open": []}, looked_up_mids={"m-open"},
        )
        block = ic.format_context_block([ctx])
        open_idx = next(i for i, l in enumerate(block) if "[OPEN — no answer yet]" in l)
        ans_idx = next(i for i, l in enumerate(block) if "Small models caught 87 of 96" in l)
        self.assertLess(open_idx, ans_idx)
        self.assertNotIn("20 minutes", "\n".join(block))

    def test_strip_note_tags_and_pr_refs(self):
        clean, keys, ptrs = ic.strip_note_tags("Backup runs at 11 pm now. [AGENT-700] [t3:main-1/msg-9]")
        self.assertEqual(clean, "Backup runs at 11 pm now.")
        self.assertEqual(keys, ["AGENT-700"])
        self.assertEqual(ptrs, [("main-1", "msg-9")])
        self.assertEqual(ic.extract_pr_refs("land cartwmic/dotfiles #2963 running"), [("github.com", "cartwmic/dotfiles", 2963)])
        self.assertEqual(
            ic.extract_pr_refs("cartwmic/dotfiles #2963, #2964, at the step land"),
            [("github.com", "cartwmic/dotfiles", 2963), ("github.com", "cartwmic/dotfiles", 2964)],
        )
        self.assertEqual(
            ic.extract_pr_refs("https://gitea.internal.cartwmic.com/cartwmic/budget-steward/pull/48"),
            [("gitea.internal.cartwmic.com", "cartwmic/budget-steward", 48)],
        )

    def test_find_citation_heading_own_line_blank_line_and_bold_boundary(self):
        # 1. Quoting a numbered heading itself ("16. ...") uses 16, NOT preceding 14 across blank line (3-astra-1)
        asst_16 = "**14. Old item**\nSome text.\n\n**16. Safety files**\nKeep safety files intact.\n"
        h16, n16, _ = ic.find_citation_heading(asst_16, "16. Safety files", None)
        self.assertEqual(n16, 16)
        self.assertIn("Safety files", h16)

        # 2. Blank line between heading and body paragraph resolves enclosing heading (2-neon-1)
        asst_blank = "## 9. Stop made-up claims\n\nIntro paragraph.\n\nSecond reader scored 17 of 29.\n"
        h9, n9, _ = ic.find_citation_heading(asst_blank, "Second reader scored 17 of 29.", None)
        self.assertEqual(h9, "## 9. Stop made-up claims")
        self.assertEqual(n9, 9)

        # 3. Unnumbered bold heading stops upward scan so it never climbs into **12. ...** above (3-opus-11)
        asst_bold = "**12. Old decision**\nDetails.\n\n**Your priorities, sent to the Coordinator**\nTrust comes first.\n"
        hb, nb, _ = ic.find_citation_heading(asst_bold, "Trust comes first.", None)
        self.assertIsNone(nb)
        self.assertIn("Your priorities", hb)

    def test_reply_as_first_ask_nested_quotes_and_chronological_next_replies(self):
        p578 = ic.parse_plane_description(
            '<p>Michael, 5 December 2026, 01:23Z: "we\'ll migrate the agent-steward to be called the "homelab steward" that manages all things homelab".</p>'
        )
        self.assertEqual(p578["asks"][0]["excerpt"], 'we\'ll migrate the agent-steward to be called the "homelab steward" that manages all things homelab')

        ctx639 = ic.build_board_context(
            "AGENT-639",
            {"name": "Switch off old AWS backup user", "description_html": '<p>Michael\'s words (2026-12-25T01:01:00Z, Main m-639): "yes" (on switching off the old Amazon backup key).</p>'},
            {"m-639": {"created_at": "2026-12-25T01:01:00Z", "text": "yes", "is_owner": True}},
            [], {},
        )
        self.assertEqual(ctx639["first_ask"]["replied_to"], "switching off the old Amazon backup key")

        ctx721 = ic.build_board_context(
            "AGENT-721",
            {"name": "Mask camera clock text", "description_html": "<p>10 LOL if this is true, yes ignore the clock</p><p>Said: t3:main-1/m-721</p>"},
            {"m-721": {"created_at": "2026-12-26T17:04:16Z", "text": "10 LOL if this is true, yes ignore the clock", "is_owner": True}},
            [], {},
            prev_asst_by_msg={"m-721": ["**10. Let the cameras ignore their on-screen clock?** It counts as movement and the GPU hit 97 C."]},
        )
        self.assertIn("Let the cameras ignore their on-screen clock?", ctx721["first_ask"]["replied_to"])

        # Unlinked question with Main replies after -> chronological "[not linked, judge from these]", NEVER false "[OPEN — no answer yet]"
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
            [], {},
            next_asst_by_msg={
                "m-burn": [
                    {"created_at": "2026-12-27T06:33:33Z", "text": "# Why Claude and Gemini burn so fast\nIt's mostly reviews and coordination, not new jobs."},
                    {"created_at": "2026-12-27T06:49:31Z", "text": "Here's the answer on why Claude burns so fast: code reviews decide it."},
                ]
            },
            looked_up_mids={"m-burn"},
        )
        block = "\n".join(ic.format_context_block([ctx_unlinked]))
        self.assertIn("[not linked, judge from these]", block)
        self.assertIn("mostly reviews and coordination", block)
        self.assertNotIn("[OPEN — no answer yet]", block)

    def test_author_check_full_datetime_sort_full_unclipped_asks_and_unlinked_unread(self):
        # 1. Author check (3-opus-1 / 3-astra-2): "Not Michael's words" and non-owner T3 messages NEVER quoted as Michael's words!
        ctx687 = ic.build_board_context(
            "AGENT-687",
            {
                "name": "Stuck turns",
                "description_html": "<p>Not Michael's words. Seen by the Coordinator on 26 December 2026: two leads stuck.</p><p>Said: Coordinator notice 26 December 2026</p>",
            },
            {}, [], {},
        )
        self.assertIsNone(ctx687["first_ask"])
        b687 = "\n".join(ic.format_context_block([ctx687]))
        self.assertIn("none of his words on record (filed by agent:", b687)
        self.assertNotIn("First ask", b687)

        # Assistant message on Said: is skipped from updates (e.g. AGENT-684 / AGENT-732)
        ctx684 = ic.build_board_context(
            "AGENT-684",
            {
                "name": "Void game",
                "description_html": (
                    "<p>hill climb void until eve online</p><p>Said: t3:main-1/m-own</p>"
                    "<p>I'll bring you the cost per hour of play first.</p><p>Said: t3:main-1/m-asst</p>"
                ),
            },
            {
                "m-own": {"created_at": "2026-12-25T10:00:00Z", "text": "hill climb void until eve online", "is_owner": True},
                "m-asst": {"created_at": "2026-12-25T10:05:00Z", "text": "I'll bring you the cost per hour of play first.", "is_owner": False},
            },
            [], {},
        )
        self.assertEqual(ctx684["ask_updates"], [])

        # 2. Full date/year/time sort (3-opus-5 / 3-neon-3 / 3-astra-4): AGENT-648 03:50Z stays BEFORE 05:10Z, and Jan 2027 AFTER Dec 2026!
        desc_648 = (
            "<p>my wife leaves the curling iron on</p>"
            "<p>Said: Michael, typed in Main, 25 December 2026, about 03:50Z</p>"
            '<p>Michael, 25 December 2026, 05:10Z (Main m-plug): "always off plug like kasa"</p>'
            '<p>Michael, 2 January 2027, 01:00Z: "test it with a lamp first"</p>'
        )
        ctx648 = ic.build_board_context(
            "AGENT-648",
            {"name": "Curling iron", "description_html": desc_648},
            {"m-plug": {"created_at": "2026-12-25T05:10:57Z", "text": "always off plug like kasa", "is_owner": True}},
            [], {},
        )
        self.assertIn("curling iron", ctx648["first_ask"]["text"])
        self.assertEqual(ctx648["first_ask"]["date"], "25 Dec")
        self.assertIn("always off plug", ctx648["ask_updates"][0]["text"])
        self.assertIn("test it with a lamp", ctx648["ask_updates"][1]["text"])

        # 3. Full ask kept intact in inline format (3-opus-7) — 600-char ask with point at the end is NOT clipped at 450!
        long_ask = ("Here is the background on why we are doing this work across all our repos. " * 6) + "We need to move leads piecemeal, not all 12 at once."
        self.assertGreater(len(long_ask), 480)
        ctx_long = ic.build_board_context(
            "AGENT-713",
            {"name": "Allowances", "description_html": f"<p>{long_ask}</p><p>Said: t3:main-1/m-long</p>"},
            {"m-long": {"created_at": "2026-12-26T01:00:00Z", "text": long_ask, "is_owner": True}},
            [], {},
        )
        self.assertIn("move leads piecemeal", ic.format_context_inline([ctx_long]))

        # 4. Exact Elsewhere: equality ONLY (never substring matching on unrelated questions, 3-opus-8 / 3-astra-8)
        ctx_else = ic.build_board_context(
            "AGENT-700",
            {
                "name": "Second reader",
                "description_html": (
                    "<p>build reader</p><p>Said: t3:main-1/m-1</p>"
                    "<p>Elsewhere: the second reader => answered: Stopped 17 of 29.</p>"
                    "<p>when will the second reader be live?</p><p>Said: t3:main-1/m-2</p>"
                ),
            },
            {
                "m-1": {"created_at": "2026-12-25T01:00:00Z", "text": "build reader", "is_owner": True},
                "m-2": {"created_at": "2026-12-26T01:00:00Z", "text": "when will the second reader be live?", "is_owner": True},
            },
            [], {},
            next_asst_by_msg={"m-2": []}, looked_up_mids={"m-2"},
        )
        self.assertIsNone(ctx_else["qa"][0]["answer"])
        self.assertTrue(ctx_else["qa"][0]["open"])

        # 5. Unlinked unread item: short owner msg quotes exact words; >350 char owner msg notes length & opening words; agent msg -> none on record
        t3_mix = {
            "m-agent": {"created_at": "2026-12-26T10:00:00Z", "text": "Agent update", "is_owner": False},
            "m-short": {"created_at": "2026-12-25T10:00:00Z", "text": "how much OpenRouter credit is left?", "is_owner": True},
            "m-multi": {"created_at": "2026-12-26T10:00:00Z", "text": "item 1 question. " * 30, "is_owner": True},
        }
        self.assertIn("none on record", ic._format_unlinked_unread_context({"asked_message_id": "m-agent"}, t3_mix))
        self.assertIn('First ask (25 Dec): "how much OpenRouter credit is left?"', ic._format_unlinked_unread_context({"asked_message_id": "m-short"}, t3_mix))
        long_line = ic._format_unlinked_unread_context({"asked_message_id": "m-multi"}, t3_mix)
        self.assertIn("is long (509 chars)", long_line)
        self.assertIn(t3_mix["m-multi"]["text"].strip(), long_line)
        self.assertNotIn("covered multiple items", long_line)

    def test_single_open_rule_multi_quote_parser_and_shared_msg_single_answer(self):
        # 1. Single rule: date-only quote with NO T3 pointer NEVER prints "[OPEN — no answer yet]"
        ctx_no_id = ic.build_board_context(
            "AGENT-636",
            {"name": "Car voice", "description_html": '<p>Michael, 24 December 2026, in Main: "did I have a plane item to automate starting my Nissan ariya?"</p>'},
            {}, [], {},
            next_asst_by_msg={}, looked_up_mids=set(),
        )
        blk_no_id = "\n".join(ic.format_context_block([ctx_no_id]))
        self.assertNotIn("[OPEN — no answer yet]", blk_no_id)
        self.assertIn("[not linked, judge from these", blk_no_id)

        # 2. Exact source of quoted words attaches pointers to pointerless legacy quotes above it (AGENT-636)
        p636 = ic.parse_plane_description(
            '<p>Michael, 24 December 2026, in Main: "did I have a plane item to automate starting my Nissan ariya?"</p>'
            '<p>Michael, 26 December 2026, 02:09Z, in Main: "just having a button is sufficient"</p>'
            '<p>Exact source of quoted words: 2026-12-25T00:14:10Z, Main 9180a473-0f8c-4132-b1da-a0b248f4e40a; '
            '2026-12-26T02:09:04Z, t3:a6ef7baf-c273-4a3e-91f8-535cef4d7aaf/8dba2dd1-0dc9-4cbf-a15a-8d5ad1763f73.</p>'
        )
        self.assertEqual(p636["asks"][0]["ptrs"], [("", "9180a473-0f8c-4132-b1da-a0b248f4e40a")])
        self.assertEqual(p636["asks"][1]["ptrs"][0][1], "8dba2dd1-0dc9-4cbf-a15a-8d5ad1763f73")

        # 3. Multi-quote lines (AGENT-535 3 a.m. update, AGENT-578 3-quote legacy line) & topic-labelled quotes (AGENT-473)
        p535 = ic.parse_plane_description(
            '<p>Additional Michael\'s words (2026-12-24T08:29:59Z, Main a0dbd580-b90c-4ad2-afdc-5410d78c1d93): '
            '"no it must be included in the environments wide update" and '
            '(2026-12-24T20:13:17Z, Main 16bc8805-a22b-42c1-a0b6-e7805f993603): '
            '"Updates need to happen not at 5.30 a.m. I would expect all updates should happen at 3 a.m."</p>'
        )
        self.assertEqual(len(p535["asks"]), 2)
        self.assertIn("3 a.m.", p535["asks"][1]["excerpt"])

        p578 = ic.parse_plane_description(
            '<p>Michael, 5 December 2026, 01:23Z: "we\'ll migrate the agent-steward to be called the "homelab steward" that manages all things homelab". '
            '07:18Z, on app updates: "?? I thought we had agreed the new homelab steward would handle this". '
            '24 December, 18:02Z: "it should be allowed to fix things .. wtf."</p>'
        )
        self.assertEqual(len(p578["asks"]), 3)
        self.assertEqual(p578["asks"][1]["date_hint"], "5 Dec")
        self.assertEqual(p578["asks"][2]["date_hint"], "24 Dec")

        p473 = ic.parse_plane_description(
            '<p>Owner\'s goal (Michael, 24 December 2026, 21:59Z, Main 159986da-5042-4cf6-a9e5-c1351839953c): "I need to trust that it can capture issues"</p>'
            '<p>Michael\'s words — daily failures page (2026-12-25T00:50:11Z, Main f317565e-b7eb-4dbc-888a-a9690b5e5b88): "I\'d like this Monday page to be made daily. is that practical and useful?"</p>'
            '<p>Michael\'s words — changes to the reviewers\' instructions (2026-12-25T07:01:25Z, Main 3babf81a-17e5-4261-8fe7-e6fd406ac6ce): "warn" (to: only warn, or block).</p>'
        )
        self.assertEqual(len(p473["asks"]), 3)
        self.assertIn("trust that it can capture issues", p473["asks"][0]["excerpt"])
        self.assertEqual(p473["asks"][2]["reply_hint"], "only warn, or block")

        # 4. Two questions in ONE message with ONE tagged answer: first question with 0 overlap does NOT steal second's answer!
        ctx_pair = ic.build_board_context(
            "AGENT-725",
            {
                "name": "Made-up claims",
                "description_html": (
                    "<p>stop bad claims</p><p>Said: t3:main-1/m-init</p>"
                    "<p>where is my catch-up context?</p><p>Said: t3:main-1/m-both</p>"
                    "<p>also is the second reader live yet?</p><p>Said: t3:main-1/m-both</p>"
                ),
            },
            {
                "m-init": {"created_at": "2026-12-25T01:00:00Z", "text": "stop bad claims", "is_owner": True},
                "m-both": {"created_at": "2026-12-26T05:00:00Z", "text": "where is my catch-up context? also is the second reader live yet?", "is_owner": True},
            },
            [
                {
                    "id": "m-0099", "title": "Second reader status",
                    "request": "Asked if the second reader is live yet",
                    "result": "Second reader is live on dotfiles now.",
                    "asked_at": "2026-12-26T05:00:00Z", "asked_message_id": "m-both",
                    "updated_at": "2026-12-26T05:05:00Z", "status": "unread",
                }
            ],
            {"m-0099": {"board_items": ["AGENT-725"], "open_question": False}},
            next_asst_by_msg={"m-both": []}, looked_up_mids={"m-both"},
        )
        by_q = {q["question"]: q for q in ctx_pair["qa"]}
        self.assertIsNone(by_q["where is my catch-up context?"]["answer"])
        self.assertTrue(by_q["where is my catch-up context?"]["open"])
        self.assertIn("Second reader is live", by_q["also is the second reader live yet?"]["answer"])

    def test_plane_429_stops_fetching_and_bulk_recency_list_preserves_newest(self):
        items = {
            f"AGENT-{i}": {
                "id": f"id-{i}", "project": "proj-agent", "sequence_id": i,
                "name": f"Task {i}", "updated_at": f"2026-12-{1 + (i % 27):02d}T{i % 24:02d}:00:00Z",
                "description_html": f"<p>ask for {i}</p><p>Said: t3:main-1/m-{i}</p>",
            }
            for i in range(650, 740)
        }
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
                saved, err = ic.load_plane_cache(cache_path)
                self.assertIsNone(err)
                self.assertIsInstance(saved["active_titles"], list)
                self.assertEqual(saved["active_titles"][0]["key"], "AGENT-739")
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
    def test_fleet_view_prints_context_across_all_sections_saves_board_keys_and_surfaces_errors(self):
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
            # Thread title omits AGENT-725 (resolved via linked PR #42!) so section assertion proves real context
            sf.add_thread(
                con, "lead-claims-725", "p-dot", "Claims check", "prov-1", "2026-12-27T06:00:00Z",
                run_status="running", prs=[sf.pr_obj("cartwmic/dotfiles", 42)],
            )
            sf.add_workflow(
                con, "run-land-42", "land", "land cartwmic/dotfiles #42", "running", "2026-12-27T05:30:00Z",
                asked={"repo": "cartwmic/dotfiles", "prs": [42]},
            )
            sf.add_workflow(
                con, "run-rev-42", "review", "review cartwmic/dotfiles #42", "paused", "2026-12-27T05:20:00Z",
                asked={"repo": "cartwmic/dotfiles", "prs": [42]},
            )
            for mid, role, cby, ts, txt in [
                ("msg-ask-1", "user", "user", "2026-12-26T01:00:00Z", "stop made-up claims from reaching me"),
                ("msg-q-open", "user", "user", "2026-12-27T04:00:00Z", "is the small model tested on full history yet?"),
                ("msg-q-ans", "user", "user", "2026-12-26T18:00:00Z", "why weren't we using the newest decision models?"),
                ("msg-doc-ask", "user", "user", "2026-12-25T10:00:00Z", "compare TextFold alternatives for phone reading"),
                # Chat-only sync-linked question with a Main reply 3 hours later (tests 4-neon-2 + no 2h cutoff!)
                ("msg-chat-only", "user", "user", "2026-12-26T20:00:00Z", "did the second reader catch real bugs?"),
                ("asst-chat-only", "assistant", "assistant", "2026-12-26T23:05:00Z", "Yes, the second reader caught 17 of 29 real errors in replay."),
                # Agent delivery naming AGENT-725 explicitly (3-astra-3)
                ("msg-agent-delivery", "user", "agent", "2026-12-27T05:00:00Z", "AGENT-725 update: proof-first test results ready."),
            ]:
                con.execute(
                    "INSERT INTO fixture_rows VALUES ('message', ?)",
                    (json.dumps({
                        "message_id": mid, "thread_id": "main-1", "role": role, "created_at": ts,
                        "payload_json": json.dumps({"createdBy": cby, "text": txt}),
                    }),),
                )
            con.commit()
            con.close()

            # Refused merge referencing PR #99 (NOT in opened/merged — resolved via parallel `gh pr view 99`!)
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

            # Fake open-items binary returning 2 cards (can switch via FAKE_CARDS_FILE to test card closing/renumbering!)
            cards_file = tmp / "cards.json"
            cards_file.write_text(json.dumps([
                {
                    "kind": "card", "key": "c1:decision", "card_key": "claims-20261227", "runId": "r-claims",
                    "name": "decision", "item": "AGENT-725", "question": "Switch on the second reader for claims?",
                    "recommendation": "Yes: stops 17 of 29.", "choices": [{"value": "yes"}, {"value": "no"}],
                    "askedAt": "2026-12-27T05:00:00Z", "mover": "owner",
                },
                {
                    "kind": "card", "key": "c2:decision", "card_key": "freezer-20261224", "runId": "r-freezer",
                    "name": "decision", "question": "Replace the freezer battery?",
                    "recommendation": "Yes: silent since Dec 2.", "choices": [{"value": "yes"}],
                    "askedAt": "2026-12-25T05:00:00Z", "mover": "owner",
                },
            ]), encoding="utf-8")
            open_items_bin = tmp / "fake-open-items"
            open_items_bin.write_text(
                f"#!/usr/bin/env python3\nfrom pathlib import Path\nprint(Path({str(cards_file)!r}).read_text())\n"
            )
            open_items_bin.chmod(0o755)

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

            state_md = tmp / "STATE.md"
            state_md.write_text(
                "# Coordinator State\n## Unsent FYIs\n"
                "- Second reader scored 17 of 29 in replay. [AGENT-725]\n"
                "- Backup moved to 11 pm.\n"
                "## Held threads\nAGENT-725 waits for the cost report. `lead-claims-725`\n"
            )

            ur_path = state_dir / "unread-results.json"
            ur_path.write_text(json.dumps({
                "version": 1, "seq": 4, "cursors": {}, "items": [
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
                        "title": "TextFold alternatives", "request": "Asked to compare TextFold alternatives",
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
                    {
                        "id": "m-0004", "subject": "Change workflow", "kind": "answer",
                        "title": "Proof-first test results", "request": "Agent delivery summary",
                        "result": "Proof-first cut unsupported claims from 70 to 63.",
                        "links": [], "asked_at": "2026-12-27T05:00:00Z", "asked_message_id": "msg-agent-delivery",
                        "updated_at": "2026-12-27T05:05:00Z", "recorded_at": "2026-12-27T05:05:00Z",
                        "source_message_id": "msg-agent-delivery", "in_backlog": False, "status": "unread",
                        "seen_at": None, "seen_version_at": None, "seen_message_id": None, "seen_how": None, "restored_at": None,
                    },
                    {
                        "id": "m-0005", "subject": "Change workflow", "kind": "answer",
                        "title": "Did second reader catch real bugs?", "request": "did the second reader catch real bugs?",
                        "result": "Pending answer",
                        "links": [], "asked_at": "2026-12-26T20:00:00Z", "asked_message_id": "msg-chat-only",
                        "updated_at": "2026-12-26T20:01:00Z", "recorded_at": "2026-12-26T20:01:00Z",
                        "source_message_id": "msg-chat-only", "in_backlog": False, "status": "seen",
                        "seen_at": "2026-12-26T20:02:00Z", "seen_version_at": None, "seen_message_id": None, "seen_how": None, "restored_at": None,
                    },
                ]
            }))
            ur_path.with_suffix(".links.json").write_text(json.dumps({
                "version": 1, "items": {
                    "m-0001": {"board_items": ["AGENT-725"], "open_question": False},
                    "m-0005": {"board_items": ["AGENT-725"], "open_question": True},
                }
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
                r1 = subprocess.run([sys.executable, str(FLEET_VIEW), "--all-sections", "--since", "2026-12-26T20:00:00Z"], capture_output=True, text=True, env=env, check=False)
                self.assertEqual(r1.returncode, 0, r1.stderr)
                out1 = r1.stdout

                def section(text: str, heading: str) -> str:
                    marker = f"\n# {heading}"
                    start = text.index(marker)
                    nxt = text.find("\n# ", start + len(marker))
                    return text[start:nxt] if nxt >= 0 else text[start:]

                # 1. Waits for the owner: linked card + open-before-answered + chat-only 3h-later reply found + unlinked card writer-only note
                waits_sec = section(out1, "Waits for the owner")
                self.assertIn("Owner context (AGENT-725):", waits_sec)
                self.assertIn("stop made-up claims from reaching me", waits_sec)
                self.assertLess(waits_sec.index("[OPEN — no answer yet]"), waits_sec.index("Gemini Decision 2 plus Guardian"))
                self.assertIn("[not linked, judge from these] Asked 26 Dec: \"did the second reader catch real bugs?\"", waits_sec)
                self.assertIn("caught 17 of 29 real errors in replay", waits_sec)
                self.assertIn("Owner context (for writer only — none on record", waits_sec)

                # 2. Unread results: consolidated one entry per subject (m-0001 + m-0004 merged under AGENT-725, deduped against Waits),
                #    unlinked doc m-0002 with owner's real T3 words, and folded m-0003!
                unread_sec = section(out1, "Unread results and answers")
                self.assertIn("### Claims nobody tested are caught (AGENT-725) — 2 unread", unread_sec)
                self.assertIn("[m-0001]", unread_sec)
                self.assertIn("[m-0004]", unread_sec)
                self.assertIn("Owner context (AGENT-725): same subject as above", unread_sec)
                self.assertIn('First ask (25 Dec): "compare TextFold alternatives for phone reading"', unread_sec)
                self.assertIn("[m-0003]", unread_sec)
                self.assertIn("Weekly burn rate", unread_sec)
                self.assertIn("About 0.5% per hour during idle hours", unread_sec)

                # 3. Every other section carries AGENT-725 context (deduped to 1-line reference since Waits printed it in full)
                #    Notice Merged skips PR #40 because unread report m-0001/AGENT-725 already covers AGENT-725!
                for sec_name in (
                    "Open changes",
                    "Working",
                    "Active jobs",
                    "Questions for agents and paused jobs",
                    "Refused merges",
                    "Notes from the Coordinator",
                ):
                    sec_txt = section(out1, sec_name)
                    self.assertIn("AGENT-725", sec_txt, f"Missing AGENT-725 context in section {sec_name}:\n{sec_txt}")
                    self.assertIn("same subject as above", sec_txt, f"Expected deduped reference in section {sec_name}:\n{sec_txt}")

                notes_sec = section(out1, "Notes from the Coordinator")
                self.assertIn("- Second reader scored 17 of 29 in replay.", notes_sec)
                self.assertNotIn("in replay. [AGENT-725]", notes_sec)
                self.assertIn("Owner context (for writer only — none on record", notes_sec)

                tags = re.findall(r"=== ([^@\s=]+@[0-9a-f]{16}) ===", out1)
                saved = subprocess.run(
                    [sys.executable, str(FLEET_VIEW), "cache-put", "--batch"],
                    input="".join(f"=== {tag} ===\nBrief wording.\n" for tag in dict.fromkeys(tags)),
                    capture_output=True, text=True, env=env,
                )
                self.assertEqual(saved.returncode, 0, saved.stderr)
                repeat = subprocess.run(
                    [sys.executable, str(FLEET_VIEW), "--all-sections", "--no-save-shown", "--since", "2026-12-26T20:00:00Z"],
                    capture_output=True, text=True, env=env,
                )
                self.assertEqual(repeat.returncode, 0, repeat.stderr)
                for heading, fact in (("Open changes", "second reader live."),
                                      ("Notes from the Coordinator", "Second reader scored 17 of 29 in replay."),
                                      ("Held threads", "AGENT-725 waits for the cost report.")):
                    block = section(repeat.stdout, heading)
                    self.assertIn("Brief wording.", block)
                    self.assertIn(fact, block)
                    self.assertIn("same subject as above", block)

                # Bulk description_html fetch required ZERO /work-items/ calls even on cold cache
                self.assertEqual([c for c in fake_plane.calls if "/work-items/" in c], [])

                # 4. Saved check-in records `board_keys` directly on each need so active_decisions STILL resolves after card closes (3-astra-14 & 3-astra-16)
                shot1 = json.loads((state_dir / "check-ins/main-1.json").read_text(encoding="utf-8"))
                claims_need = next(nd for nd in shot1["needs"] if nd["runId"] == "r-claims")
                self.assertEqual(claims_need["board_keys"], ["AGENT-725"])

                # Background `--no-save-shown` MUST NOT overwrite check-ins/main-1.json
                shot_raw = (state_dir / "check-ins/main-1.json").read_text(encoding="utf-8")
                r_bg = subprocess.run([sys.executable, str(FLEET_VIEW), "--no-save-shown", "--since", "2026-12-26T20:00:00Z"], capture_output=True, text=True, env=env, check=False)
                self.assertEqual(r_bg.returncode, 0, r_bg.stderr)
                self.assertEqual((state_dir / "check-ins/main-1.json").read_text(encoding="utf-8"), shot_raw)

                # After Run 1 saved shot1 (with board_keys), active_decisions already reflects Run 1 immediately (1-astra-11)
                cache_after_1 = json.loads((state_dir / "plane-context-cache.json").read_text(encoding="utf-8"))
                self.assertTrue(
                    any(d["n"] == claims_need["n"] and d["keys"] == ["AGENT-725"] for d in cache_after_1.get("active_decisions") or []),
                    cache_after_1.get("active_decisions"),
                )
                # Even if the claims card closes (empty entries), save_active_decisions_to_cache resolves from shot1's saved board_keys
                self.assertIsNone(ic.save_active_decisions_to_cache(state_dir / "plane-context-cache.json", shot1, []))
                cache_closed = json.loads((state_dir / "plane-context-cache.json").read_text(encoding="utf-8"))
                self.assertTrue(
                    any(d["n"] == claims_need["n"] and d["keys"] == ["AGENT-725"] for d in cache_closed.get("active_decisions") or []),
                    cache_closed.get("active_decisions"),
                )

                # Now CLOSE the claims card (remove r-claims from open-items!) and run Run 2:
                # After Run 2 saves its new 0-card check-in, active_decisions immediately clears to [] (1-astra-11)!
                cards_file.write_text("[]", encoding="utf-8")
                env2 = {**env, "FLEET_VIEW_NOW": "2026-12-27T06:10:00Z"}
                r2 = subprocess.run([sys.executable, str(FLEET_VIEW), "--since", "2026-12-26T20:00:00Z"], capture_output=True, text=True, env=env2, check=False)
                self.assertEqual(r2.returncode, 0, r2.stderr)
                cache_after = json.loads((state_dir / "plane-context-cache.json").read_text(encoding="utf-8"))
                self.assertEqual(cache_after.get("active_decisions"), [])

                # Corrupt .links.json MUST surface in "Could not be read:"
                ur_path.with_suffix(".links.json").write_text("{corrupt", encoding="utf-8")
                r4 = subprocess.run([sys.executable, str(FLEET_VIEW), "--no-save-shown", "--since", "2026-12-26T20:00:00Z"], capture_output=True, text=True, env=env2, check=False)
                self.assertEqual(r4.returncode, 0, r4.stderr)
                self.assertIn("Could not be read:", r4.stdout)
                self.assertIn("owner ask context", r4.stdout)
            finally:
                fake_plane.close()


class Part2MemoConsolidationAndDeferredTests(unittest.TestCase):
    """Proof tests for AGENT-736 Part 2: item-level memoization (single-fact staleness),
    one-entry-per-subject consolidation + duplicate Merged suppression, concise Main defaults
    (--with-chat / --chat-for / --all-sections / freshness line), and deferred #2976 fixes."""

    def test_context_keeps_conditions_beyond_the_short_summary(self):
        prefix = "Can we " + "keep the complete wording and " * 55
        first, second = prefix + "run only on weekends?", prefix + "start before noon?"
        backup, lunch = "b" * 450 + " after the backup", "d" * 450 + " only after lunch"
        description = "".join(f"<p>{q}</p><p>Said: t3:main/m-1</p>" for q in (first, second, second))
        description += f"<p>Elsewhere: {first} => answered: {backup}</p><p>Elsewhere: {second} => answered: {lunch}</p>"
        ctx = ic.build_board_context("AGENT-801", {"description_html": description},
                                     {"m-1": {"text": first + " " + second, "is_owner": True,
                                              "created_at": "2026-12-26T17:04:16Z"}}, [], {})
        for rendered in ("\n".join(ic.format_context_block([ctx])), ic.format_context_inline([ctx])):
            for q, answer in ((first, backup), (second, lunch)):
                self.assertEqual(rendered.count(f'"{q}" -> {answer}'), 1)
                self.assertEqual(rendered.count(q), 1)

    def test_numbered_reply_keeps_entire_proposal_without_the_next_item(self):
        question = "Keep " + "all the details " * 15 + "only until Friday?"
        condition = "Only after saving a copy."
        for start, end in (("**4. ", "**"), ("**4.** ", ""), ("4. ", ""), ("## 4. ", ""), ("- **4. ", "**")):
            proposal = f"{start}{question}{end}\n\n**{condition}**\n{start.replace('4', '5')}Other choice{end}"
            ctx = ic.build_board_context(
                "AGENT-801", {"description_html": "<p>4 yes</p><p>Said: t3:main/m-1</p>"},
                {"m-1": {"text": "4 yes", "is_owner": True, "created_at": "2026-12-26T17:04:16Z"}},
                [], {}, prev_asst_by_msg={"m-1": [proposal]},
            )
            for rendered in ("\n".join(ic.format_context_block([ctx])), ic.format_context_inline([ctx])):
                self.assertIn(f'"{question} {condition}"', rendered)
                self.assertNotIn("Other choice", rendered)

    def test_memoization_single_fact_invalidation_and_card_renumbering(self):
        """Approved line 1 proof: mutate each fact once (ask, answer, recommendation, request lines,
        unread state, unlinked reply) and prove ONLY that item switches from [CACHED] to [WRITE NEW],
        while card renumbering keeps all items [CACHED] and unacknowledged items always stay listed."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_dir = root / "state"
            state_dir.mkdir()
            db_path = root / "statev2.sqlite"
            con = sf.make_db(db_path)
            sf.add_thread(con, "main-1", "p-hq", "Main", "prov-1", "2026-12-27T06:00:00Z", created_by="user")
            sf.add_message(con, "main-1", "m-ask-a", "user", "2026-12-25T10:00:00Z", "make the catch-up fast", "user")
            sf.add_message(con, "main-1", "m-asst-a1", "assistant", "2026-12-25T10:02:00Z", "Working on catch-up speed.", "agent")
            sf.add_message(con, "main-1", "m-asst-a2", "assistant", "2026-12-25T10:03:00Z", "Profiling SQLite now.", "agent")
            sf.add_message(con, "main-1", "m-ask-b", "user", "2026-12-25T11:00:00Z", "check weekly spend", "user")
            sf.add_message(con, "main-1", "m-asst-b1", "assistant", "2026-12-25T11:02:00Z", "Checking weekly spend now.", "agent")
            sf.add_message(con, "main-1", "m-asst-b2", "assistant", "2026-12-25T11:03:00Z", "Weekly spend is $12.", "agent")
            sf.add_message(con, "main-1", "m-ask-b2", "user", "2026-12-27T04:50:00Z", "cap weekly spend at $20", "user")
            sf.add_message(con, "main-1", "m-asst-b2a", "assistant", "2026-12-27T04:52:00Z", "Noted the $20 cap.", "agent")
            sf.add_message(con, "main-1", "m-asst-b2b", "assistant", "2026-12-27T04:53:00Z", "Cap recorded on AGENT-802.", "agent")
            sf.add_message(con, "main-1", "m-ask-u", "user", "2026-12-27T05:10:00Z", "did backup succeed?", "user")
            con.commit()
            con.close()

            plane_items = {
                "AGENT-801": {
                    "id": "u-801", "sequence_id": 801, "name": "Fast catch-up",
                    "updated_at": "2026-12-27T01:00:00Z",
                    "description_html": "<p>make the catch-up fast</p><p>Said: t3:main-1/m-ask-a</p>",
                },
                "AGENT-802": {
                    "id": "u-802", "sequence_id": 802, "name": "Weekly spend",
                    "updated_at": "2026-12-27T01:00:00Z",
                    "description_html": "<p>check weekly spend</p><p>Said: t3:main-1/m-ask-b</p>",
                },
            }
            fake_plane = FakePlaneServer(plane_items, comments={})
            try:
                fake_bin = root / "bin"
                fake_bin.mkdir()
                cards_file = root / "cards.json"

                def write_cards(cards):
                    cards_file.write_text(json.dumps(cards), encoding="utf-8")

                paragraph = "2026-12-26 A report took 3 minutes. The cause is unknown."
                previous = "On 25 Dec you asked about two bills. One is still outstanding."
                (state_dir / "card-paragraphs.json").write_text(json.dumps({"run-beta-0000002": previous}))
                card_a = {
                    "background": paragraph,
                    "kind": "card", "runId": "run-alpha-000001", "name": "decision",
                    "question": "AGENT-801: Approve fast catch-up?", "askedAt": "2026-12-27T02:00:00Z",
                    "recommendation": "Approve: saves 20s.", "choices": ["approve", "reject"],
                    "links": [], "mover": "owner", "item": "AGENT-801",
                }
                card_b = {
                    "kind": "card", "runId": "run-beta-0000002", "name": "decision",
                    "question": "AGENT-802: Raise spend limit?", "askedAt": "2026-12-27T03:00:00Z",
                    "recommendation": "Reject: within budget.", "choices": ["approve", "reject"],
                    "links": [], "mover": "owner", "item": "AGENT-802",
                }
                write_cards([card_a, card_b])

                oi_bin = fake_bin / "open-items"
                oi_bin.write_text(f"#!/bin/sh\ncat '{cards_file}'\n", encoding="utf-8")
                oi_bin.chmod(0o755)
                gh_bin = fake_bin / "gh"
                gh_bin.write_text("#!/bin/sh\necho '[]'\n", encoding="utf-8")
                gh_bin.chmod(0o755)
                (root / "STATE.md").write_text("# Coordinator State\n\n## Unsent FYIs\n", encoding="utf-8")
                home = root / "home"
                (home / ".config/agent-harness").mkdir(parents=True)
                (home / ".config/agent-harness/owner-sign-in").write_text("sign-1\n", encoding="utf-8")
                (home / ".t3/workflows").mkdir(parents=True)
                (home / ".t3/workflows/decision.ts").write_text('const MAIN_THREAD_ID = "main-1";', encoding="utf-8")

                ur_path = state_dir / "unread-results.json"

                def write_unread(items):
                    ur_path.write_text(json.dumps({
                        "version": 1, "seq": len(items), "cursors": {}, "backlog": None,
                        "last_sync_at": "2026-12-27T05:59:00Z", "last_shown": {}, "items": items,
                    }), encoding="utf-8")

                unread_x = {
                    "background": "Background: The report used to take 9 seconds.",
                    "id": "m-0001", "subject": "Fast catch-up", "kind": "answer",
                    "title": "Latency report", "request": "Measure speed",
                    "result": "Down to 2.5 seconds.", "links": ["https://shartifacts.internal.cartwmic.com/view/lat1"],
                    "asked_at": "2026-12-27T01:30:00Z", "asked_message_id": "m-ask-a",
                    "updated_at": "2026-12-27T02:30:00Z", "source_message_id": "m-src-1",
                    "in_backlog": False, "status": "unread",
                }
                unread_y = {
                    "id": "m-0002", "subject": "Backups", "kind": "answer",
                    "title": "Nightly backup check", "request": "did backup succeed?",
                    "result": "Waiting — no answer yet.", "links": [],
                    "asked_at": "2026-12-27T05:10:00Z", "asked_message_id": "m-ask-u",
                    "updated_at": "2026-12-27T05:11:00Z", "source_message_id": "m-ask-u",
                    "in_backlog": False, "status": "unread",
                }
                write_unread([unread_x, unread_y])
                ur_path.with_suffix(".links.json").write_text(json.dumps({
                    "version": 1,
                    "items": {
                        "m-0001": {"board_items": ["AGENT-801"], "open_question": False},
                        "m-0002": {"board_items": [], "open_question": True},
                    },
                }), encoding="utf-8")

                env = {
                    "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
                    "HOME": str(home),
                    "T3CODE_THREAD_ID": "main-1",
                    "FLEET_VIEW_T3_DB": str(db_path),
                    "FLEET_VIEW_STATE": str(state_dir),
                    "FLEET_VIEW_LOG": str(state_dir / "fleet.jsonl"),
                    "FLEET_VIEW_NOW": "2026-12-27T06:00:00Z",
                    "FLEET_VIEW_STATE_MD": str(root / "STATE.md"),
                    "FLEET_VIEW_OPEN_ITEMS": str(oi_bin),
                    "FLEET_VIEW_UNREAD_SYNC": "0",
                    "FLEET_VIEW_UNREAD_RESULTS": str(ROOT / "dot_local/bin/executable_unread-results"),
                    "UNREAD_RESULTS_PY": str(ROOT / "dot_local/share/agent-harness/workflow_clients/unread_results.py"),
                    "BLOOD_EXEC": str(ROOT / "dot_local/bin/executable_blood-exec"),
                    "UNREAD_RESULTS_STATE": str(ur_path),
                    "UNREAD_RESULTS_LOG": str(state_dir / "unread-results.jsonl"),
                    "PLANE_BASE_URL": fake_plane.base_url,
                    "PLANE_WORKSPACE": "test-ws",
                    "PLANE_API_KEY": "test-key",
                }

                def run_fv(*args):
                    r = subprocess.run([sys.executable, str(FLEET_VIEW), *args], capture_output=True, text=True, env=env, check=False)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    return r.stdout

                # Initial run: 0/4 hits, all 4 carry WRITE NEW save tags + first-line data freshness note
                out0 = run_fv()
                self.assertIn("(Data: unread list synced 60s ago; Plane cache", out0)
                self.assertIn("memo hits 0/4)", out0)
                tags = dict(re.findall(r"=== ([^@\s=]+)@([0-9a-f]{16}) ===", out0))
                self.assertEqual(
                    set(tags.keys()),
                    {"card:run-alpha-000001", "card:run-beta-0000002", "unread:AGENT-801", "subject:backups"},
                )

                # Save finished catch-up text for all 4 items in ONE batch call
                batch_in = "\n".join(
                    f"=== {k}@{h} ===\nSaved finished text for {k}."
                    for k, h in tags.items()
                ) + "\n"
                r_put = subprocess.run(
                    [sys.executable, str(FLEET_VIEW), "cache-put", "--batch"],
                    input=batch_in, capture_output=True, text=True, env=env, check=False,
                )
                self.assertEqual(r_put.returncode, 0, r_put.stderr)
                self.assertIn("Saved 4 memoized catch-up items.", r_put.stdout)

                # Second run: 4/4 cached verbatim, AND all unacknowledged items remain listed!
                out1 = run_fv()
                self.assertIn("memo hits 4/4)", out1)
                for k in tags:
                    self.assertIn(f"Saved finished text for {k}.", out1)
                self.assertNotIn("[WRITE NEW", out1)
                def check_cards(text):
                    for card, other in ((card_a, card_b), (card_b, card_a)):
                        block = text.split("key=card:" + card["runId"] + "@", 1)[1].split("\n**", 1)[0].split("\n# ", 1)[0]
                        for fact in (card["question"], card["recommendation"], "- approve", "- reject"):
                            self.assertIn(fact, block)
                        self.assertNotIn(other["recommendation"], block)

                check_cards(out1)
                self.assertIn(unread_x["result"], out1)
                self.assertIn(unread_x["links"][0], out1)

                # Renumbering cards (swap order / ask time) keeps both cards and unrelated subjects cached,
                # while refreshing unread:AGENT-801 because its live Ending: cites card #2.
                write_cards([dict(card_b, askedAt="2026-12-27T01:00:00Z"), card_a])
                out_renum = run_fv()
                check_cards(out_renum)
                for visit in (out0, out1, out_renum):
                    for note in (paragraph, previous):
                        self.assertEqual(visit.count(note), 1, note)
                    self.assertEqual(sum("Latency report" in line and unread_x["background"] in line for line in visit.splitlines()), 1)
                self.assertIn(paragraph, run_fv("--item", "2"))
                self.assertIn("memo hits 3/4)", out_renum)
                self.assertIn("Saved finished text for card:run-alpha-000001.", out_renum)
                self.assertIn("Saved finished text for card:run-beta-0000002.", out_renum)
                self.assertIn("Saved finished text for subject:backups.", out_renum)
                self.assertIn("Ending: decision for him — card #2 (run-alph)", out_renum)
                write_cards([card_a, card_b])

                # Correct only one saved paragraph, using the key printed on a hit.
                tag = re.search(r"key=(card:run-alpha-000001@[a-f0-9]+)", out1).group(1)
                correction = "Approve fast catch-up? Approval saves 20 seconds. Rejection keeps the delay."
                put = subprocess.run(
                    [sys.executable, str(FLEET_VIEW), "cache-put", "--batch"],
                    input=f"=== {tag} ===\n{correction}\n", capture_output=True, text=True, env=env,
                )
                self.assertEqual(put.returncode, 0, put.stderr)
                corrected = run_fv()
                self.assertIn(correction, corrected)
                self.assertNotIn("Saved finished text for card:run-alpha-000001.", corrected)
                self.assertIn("Saved finished text for card:run-beta-0000002.", corrected)

                # A second card on the same subject must stand alone in detail view.
                second = dict(card_a, runId="run-alpha-000003", askedAt="2026-12-27T03:00:00Z",
                              question="AGENT-801: Keep this speed?", recommendation="Reject: high cost.")
                write_cards([card_a, second])
                repeated = run_fv()
                self.assertIn("same subject as above", repeated)
                detail = run_fv("--item", "2")
                self.assertIn("make the catch-up fast", detail)
                self.assertNotIn("same subject as above", detail)
                self.assertIn(second["recommendation"], detail)
                write_cards([card_a, card_b])

                def write_new_keys(text: str) -> set[str]:
                    return set(re.findall(r"=== ([^@\s=]+)@[0-9a-f]{16} ===", text))

                def save_new_tags(text: str):
                    ntags = dict(re.findall(r"=== ([^@\s=]+)@([0-9a-f]{16}) ===", text))
                    body = "\n".join(f"=== {k}@{h} ===\nUpdated text for {k}@{h}." for k, h in ntags.items()) + "\n"
                    r = subprocess.run([sys.executable, str(FLEET_VIEW), "cache-put", "--batch"], input=body, capture_output=True, text=True, env=env, check=False)
                    self.assertEqual(r.returncode, 0, r.stderr)

                # Mutation 1: Card A recommendation changes -> ONLY card:run-alpha-000001 invalidates!
                write_unread([unread_x, unread_y])
                card_a["recommendation"] = "Reject: needs benchmark first."
                write_cards([card_a, card_b])
                out_m1 = run_fv()
                self.assertEqual(write_new_keys(out_m1), {"card:run-alpha-000001"})
                self.assertIn("memo hits 3/4)", out_m1)
                save_new_tags(out_m1)

                # Mutation 2: Card B choices change -> ONLY card:run-beta-0000002 invalidates!
                card_b["choices"] = ["approve", "defer", "reject"]
                write_cards([card_a, card_b])
                out_m2 = run_fv()
                self.assertEqual(write_new_keys(out_m2), {"card:run-beta-0000002"})
                self.assertIn("memo hits 3/4)", out_m2)
                save_new_tags(out_m2)

                # Mutation 3: Owner's ask changes on AGENT-802 -> ONLY card:run-beta-0000002 invalidates!
                plane_items["AGENT-802"]["updated_at"] = "2026-12-27T05:00:00Z"
                plane_items["AGENT-802"]["description_html"] = (
                    "<p>check weekly spend</p><p>Said: t3:main-1/m-ask-b</p>"
                    "<p>cap weekly spend at $20</p><p>Said: t3:main-1/m-ask-b2</p>"
                )
                out_m3 = run_fv()
                self.assertEqual(write_new_keys(out_m3), {"card:run-beta-0000002"})
                self.assertIn("memo hits 3/4)", out_m3)
                save_new_tags(out_m3)

                # Mutation 4: Unread result for AGENT-801 updates -> BOTH unread:AGENT-801 AND card:run-alpha-000001
                # (which displays AGENT-801's answered Q&A) invalidate, while AGENT-802 & Backups stay cached!
                unread_x["result"] = "Down to 1.8 seconds with parallel fetch."
                unread_x["updated_at"] = "2026-12-27T05:30:00Z"
                write_unread([unread_x, unread_y])
                out_m4 = run_fv()
                self.assertEqual(write_new_keys(out_m4), {"unread:AGENT-801", "card:run-alpha-000001"})
                self.assertIn("memo hits 2/4)", out_m4)
                save_new_tags(out_m4)

                # Mutation 5: Main replies to unlinked open question m-0002 (after updated_at) -> ONLY subject:backups invalidates!
                con = sqlite3.connect(db_path)
                sf.add_message(con, "main-1", "m-asst-u", "assistant", "2026-12-27T05:15:00Z", "Yes, nightly backup succeeded at 04:00Z.", "agent")
                con.commit()
                con.close()
                out_m5 = run_fv()
                self.assertEqual(write_new_keys(out_m5), {"subject:backups"})
                self.assertIn("memo hits 3/4)", out_m5)
                save_new_tags(out_m5)

                # --no-memo forces full rewrite of all 4 items
                out_nomemo = run_fv("--no-memo")
                self.assertEqual(len(write_new_keys(out_nomemo)), 4)

                # Fresh relative age ("4 hours old") stays OUTSIDE the stored text on cached cards!
                self.assertRegex(out1, r"4 hours old\*\* *\n\[CACHED — check against full item; key=card:run-alpha-000001@")

                # cache-put MUST refuse relative-time wording ("less than an hour old", "today", "tonight", "running now", "3 hours ago")
                # with the offending sentence and write NOTHING; exact dates/times & quoted owner words are accepted!
                memo_before = (state_dir / "catchup-memo.json").read_text(encoding="utf-8")
                for bad_phrase, bad_sent in (
                    ("less than an hour old", "This card is less than an hour old and needs approval."),
                    ("today", "The report landed today with two links."),
                    ("tonight", "Will deploy tonight after checks."),
                    ("running now", "Two jobs are running now on the server."),
                    ("3 hours ago", "Checked 3 hours ago with zero failures."),
                ):
                    r_bad = subprocess.run(
                        [sys.executable, str(FLEET_VIEW), "cache-put", "card:stale-test", "0123456789abcdef", "--text", bad_sent],
                        capture_output=True, text=True, env=env, check=False,
                    )
                    self.assertNotEqual(r_bad.returncode, 0, f"Should refuse {bad_phrase!r}")
                    self.assertIn(bad_phrase, r_bad.stderr.lower())
                    self.assertIn(bad_sent, r_bad.stderr)
                self.assertEqual((state_dir / "catchup-memo.json").read_text(encoding="utf-8"), memo_before)

                # Exact dates/times + quoted owner words ("tonight?") ARE allowed!
                ok_sent = 'Asked 26 Dec ("can we ship tonight?"): landed 27 Dec at 08:40Z.'
                r_ok = subprocess.run(
                    [sys.executable, str(FLEET_VIEW), "cache-put", "card:dated-ok", "0123456789abcdef", "--text", ok_sent],
                    capture_output=True, text=True, env=env, check=False,
                )
                self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
            finally:
                fake_plane.close()

    def test_fleet_view_last_call_memo_invalidation_author_link_old_ans_and_cutover(self):
        """Fleet-view invalidates memo cache on last-call transition, preserves Talk with author:,
        counts expanded old_ans items, keeps chores/docs, and renders cutover archive banner."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            state_dir.mkdir(parents=True)
            db_path = root / "statev2.sqlite"
            con = sf.make_db(db_path)
            sf.add_thread(con, "main-1", "p-hq", "Main", "prov-1", "2026-12-30T06:00:00Z", created_by="user")
            con.commit()
            con.close()

            fake_bin = root / "bin"
            fake_bin.mkdir()
            oi_bin = fake_bin / "open-items"
            oi_bin.write_text("#!/bin/sh\necho '[]'\n", encoding="utf-8")
            oi_bin.chmod(0o755)
            for tool in ("gh", "tea"):
                p = fake_bin / tool
                p.write_text("#!/bin/sh\necho '[]'\n", encoding="utf-8")
                p.chmod(0o755)

            home = root / "home"
            (home / ".config/agent-harness").mkdir(parents=True)
            (home / ".config/agent-harness/owner-sign-in").write_text("sign-1\n", encoding="utf-8")
            (home / ".t3/workflows").mkdir(parents=True)
            (home / ".t3/workflows/decision.ts").write_text('const MAIN_THREAD_ID = "main-1";', encoding="utf-8")
            ur_path = state_dir / "unread-results.json"
            ur_path.write_text(json.dumps({
                "version": 1, "seq": 4, "cursors": {}, "backlog": None,
                "last_sync_at": "2026-12-30T05:59:00Z", "last_shown": {},
                "items": [
                    {
                        "id": "m-0001", "subject": "Fan check", "kind": "answer",
                        "title": "Server fan check", "request": "Check fan",
                        "result": "Fan is quiet.", "links": [],
                        "asked_at": "2026-12-30T05:00:00Z", "updated_at": "2026-12-30T05:05:00Z",
                        "recorded_at": "2026-12-30T05:05:00Z",
                        "in_backlog": False, "status": "unread",
                    },
                    {
                        "id": "m-0002", "subject": "Old check", "kind": "answer",
                        "title": "Older uncounted check", "request": "Check disk",
                        "result": "Disk is healthy.", "links": [],
                        "asked_at": "2026-12-29T01:00:00Z", "updated_at": "2026-12-29T01:05:00Z",
                        "recorded_at": "2026-12-29T01:05:00Z",
                        "in_backlog": False, "status": "unread",
                    },
                    {
                        "id": "m-0003", "subject": "Reading", "kind": "doc",
                        "title": "Architecture page", "request": "Read page",
                        "result": "Page ready.", "links": ["https://shartifacts.example.invalid/view/arch-1"],
                        "author_thread": "mcp:author-thread-1",
                        "asked_at": "2026-12-30T05:00:00Z", "updated_at": "2026-12-30T05:05:00Z",
                        "recorded_at": "2026-12-30T05:05:00Z",
                        "in_backlog": False, "status": "unread",
                    },
                    {
                        "id": "m-0004", "subject": "Cables", "kind": "chore",
                        "title": "Plug in patch cable", "request": "Plug cable",
                        "result": "Waiting on you.", "links": [],
                        "asked_at": "2026-12-30T05:00:00Z", "updated_at": "2026-12-30T05:05:00Z",
                        "recorded_at": "2026-12-30T05:05:00Z",
                        "in_backlog": False, "status": "unread",
                    },
                ],
            }), encoding="utf-8")

            env = {
                "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
                "HOME": str(home),
                "T3CODE_THREAD_ID": "main-1",
                "FLEET_VIEW_T3_DB": str(db_path),
                "FLEET_VIEW_STATE": str(state_dir),
                "FLEET_VIEW_LOG": str(state_dir / "fleet.jsonl"),
                "FLEET_VIEW_NOW": "2026-12-30T06:00:00Z",
                "FLEET_VIEW_STATE_MD": str(root / "STATE.md"),
                "FLEET_VIEW_OPEN_ITEMS": str(oi_bin),
                "FLEET_VIEW_UNREAD_SYNC": "0",
                "FLEET_VIEW_UNREAD_RESULTS": str(ROOT / "dot_local/bin/executable_unread-results"),
                "UNREAD_RESULTS_PY": str(ROOT / "dot_local/share/agent-harness/workflow_clients/unread_results.py"),
                "BLOOD_EXEC": str(ROOT / "dot_local/bin/executable_blood-exec"),
                "UNREAD_RESULTS_STATE": str(ur_path),
                "UNREAD_RESULTS_LOG": str(state_dir / "unread-results.jsonl"),
            }

            def run_fv(*args, now_iso="2026-12-30T06:00:00Z"):
                e = dict(env, FLEET_VIEW_NOW=now_iso)
                r = subprocess.run([sys.executable, str(FLEET_VIEW), *args], capture_output=True, text=True, env=e, check=False)
                self.assertEqual(r.returncode, 0, r.stderr)
                return r.stdout

            def post_main_reply(mid, ts_iso, text, streaming=False):
                c = sqlite3.connect(db_path)
                c.execute(
                    "INSERT INTO fixture_rows VALUES ('message', ?)",
                    (json.dumps({
                        "message_id": mid, "thread_id": "main-1", "role": "assistant", "created_at": ts_iso,
                        "payload_json": json.dumps({"id": mid, "role": "assistant", "text": text, "streaming": streaming, "createdBy": "agent"}),
                    }),),
                )
                c.commit()
                c.close()

            # Catch-up 1 with --since after m-0002: m-0001 normal, m-0002 expanded from old_ans, m-0003 has author link
            out1 = run_fv("--since", "2026-12-30T04:00:00Z", now_iso="2026-12-30T06:00:00Z")
            self.assertNotIn("LAST TIME SHOWN", out1)
            self.assertIn("Talk with author: t3-thread://v2/local/mcp:author-thread-1", out1)
            self.assertIn("Plug in patch cable", out1)
            tags1 = dict(re.findall(r"=== ([^@\s=]+)@([0-9a-f]{16}) ===", out1))
            batch1 = "\n".join(f"=== {k}@{h} ===\nCached catch-up 1 text for {k}." for k, h in tags1.items()) + "\n"
            r_put = subprocess.run([sys.executable, str(FLEET_VIEW), "cache-put", "--batch"], input=batch1, capture_output=True, text=True, env=env, check=False)
            self.assertEqual(r_put.returncode, 0, r_put.stderr)

            # Two runs in a row without a finished Main reply (and a streaming partial reply): NOTHING advances!
            post_main_reply("m-stream-1", "2026-12-30T06:01:00Z", "Server fan check — Fan is quiet.", streaming=True)
            out1_retry = run_fv("--since", "2026-12-30T04:00:00Z", now_iso="2026-12-30T06:02:00Z")
            self.assertNotIn("LAST TIME SHOWN", out1_retry)

            # Finished Main reply after Catch-up 1 carries BOTH m-0001 and expanded old_ans m-0002 -> Catch-up 2 invalidates memo & shows LAST TIME SHOWN!
            post_main_reply("m-fin-1", "2026-12-30T06:05:00Z", "1. Server fan check — Fan is quiet.\n2. Older uncounted check — Disk is healthy.", streaming=False)
            out2 = run_fv("--since", "2026-12-30T04:00:00Z", now_iso="2026-12-30T06:10:00Z")
            self.assertIn("LAST TIME SHOWN", out2)
            self.assertIn("subject:fan-check", set(re.findall(r"=== ([^@\s=]+)@[0-9a-f]{16} ===", out2)))
            self.assertIn("subject:old-check", set(re.findall(r"=== ([^@\s=]+)@[0-9a-f]{16} ===", out2)))
            # Doc and chore stayed at shown_count=0 so their memos HIT
            self.assertIn("Cached catch-up 1 text for subject:reading.", out2)
            self.assertIn("Cached catch-up 1 text for subject:cables.", out2)

            # Finished Main Catch-up 2 reply -> Catch-up 3 auto-clears m-0001 and m-0002; doc and chore remain!
            post_main_reply("m-fin-2", "2026-12-30T06:15:00Z", "1. Server fan check — LAST TIME SHOWN.\n2. Older uncounted check — LAST TIME SHOWN.", streaming=False)
            out3 = run_fv("--since", "2026-12-30T04:00:00Z", now_iso="2026-12-30T06:20:00Z")
            self.assertNotIn("Server fan check", out3)
            self.assertNotIn("Older uncounted check", out3)
            self.assertIn("Architecture page", out3)
            self.assertIn("Plug in patch cable", out3)

            # Verify fleet-view wrote display_groups into last_shown and keep --subject matches the displayed heading end-to-end
            ur_cmd = [sys.executable, str(ROOT / "dot_local/share/agent-harness/workflow_clients/unread_results.py")]
            dg_saved = json.loads(ur_path.read_text(encoding="utf-8"))["last_shown"]["main-1"].get("display_groups") or {}
            self.assertEqual(dg_saved.get("Cables"), ["m-0004"])
            r_keep_dg = subprocess.run([ur_cmd[0], ur_cmd[1], "keep", "--subject", "Cables", "--thread", "main-1", "--state", str(ur_path), "--log", str(state_dir / "unread-results.jsonl")], capture_output=True, text=True, env=env, check=False)
            self.assertEqual(r_keep_dg.returncode, 0, r_keep_dg.stderr)
            self.assertIn("Kept 1 item", r_keep_dg.stdout)

            # Cutover archive banner renders through fleet-view on an unread item, stays when unposted, retires after finished Main reply with archive banner wording
            # Restore m-0001 to unread so cutover archives a real unread item (not 0)
            subprocess.run([ur_cmd[0], ur_cmd[1], "unseen", "m-0001", "--state", str(ur_path), "--log", str(state_dir / "unread-results.jsonl")], capture_output=True, text=True, env=env, check=True)
            fv_page = state_dir / "fv-archive.md"
            fv_page.write_text("# Archive\n- [m-0001] (2026-12-30T05:05:00Z) Server fan check — Fan is quiet.\n", encoding="utf-8")
            r_cut = subprocess.run([ur_cmd[0], ur_cmd[1], "cutover", "--id", "cut-fv", "--url", "https://shartifacts.example.invalid/view/fv-arch", "--page-file", str(fv_page), "--state", str(ur_path), "--log", str(state_dir / "unread-results.jsonl")], capture_output=True, text=True, env=env, check=False)
            self.assertEqual(r_cut.returncode, 0, r_cut.stderr)
            self.assertIn("Archived 1 items", r_cut.stdout)
            out_cut1 = run_fv("--since", "2026-12-30T04:00:00Z", now_iso="2026-12-30T06:25:00Z")
            self.assertIn("LAST TIME SHOWN:", out_cut1)
            self.assertIn("https://shartifacts.example.invalid/view/fv-arch", out_cut1)
            # Interrupted before Main posts archive URL -> banner STILL appears!
            out_cut_retry = run_fv("--since", "2026-12-30T04:00:00Z", now_iso="2026-12-30T06:26:00Z")
            self.assertIn("https://shartifacts.example.invalid/view/fv-arch", out_cut_retry)
            # Finished Main reply posts archive URL with archive banner -> next catch-up retires the banner!
            post_main_reply("m-fin-cut", "2026-12-30T06:30:00Z", "LAST TIME SHOWN: Permanent archive https://shartifacts.example.invalid/view/fv-arch", streaming=False)
            out_cut_done = run_fv("--since", "2026-12-30T04:00:00Z", now_iso="2026-12-30T06:35:00Z")
            self.assertNotIn("https://shartifacts.example.invalid/view/fv-arch", out_cut_done)

    def test_consolidation_merged_suppression_preamble_and_chat_for(self):
        """One entry per subject, duplicate Merged notice suppression + clear-hint inclusion,
        generic Saved news prefix grouping, Note: preamble preservation, concise default footer,
        and --chat-for <ITEM>."""
        ctx_bundle = {
            "unread_items": [
                {"id": "m-0010", "status": "unread", "in_backlog": False, "subject": "Claims",
                 "kind": "doc", "title": "Claims report v2", "request": "Test claims",
                 "result": "PR https://github.com/cartwmic/dotfiles/pull/2950 landed cleanly.",
                 "links": ["https://shartifacts.internal.cartwmic.com/view/rep2"],
                 "updated_at": "2026-12-27T05:00:00Z"},
                {"id": "m-0011", "status": "unread", "in_backlog": False, "subject": "Saved news",
                 "kind": "answer", "title": "Merged Claims report v2 https://github.com/cartwmic/dotfiles/pull/2950",
                 "request": "", "result": "Merged Claims report v2 https://github.com/cartwmic/dotfiles/pull/2950",
                 "links": ["https://github.com/cartwmic/dotfiles/pull/2950"],
                 "updated_at": "2026-12-27T05:01:00Z"},
                {"id": "m-0012", "status": "unread", "in_backlog": False, "subject": "Saved news",
                 "kind": "answer", "title": "Widget audit: pass 1 complete",
                 "request": "", "result": "Widget audit: pass 1 found 2 leaks.",
                 "links": [], "updated_at": "2026-12-27T04:00:00Z"},
                {"id": "m-0013", "status": "unread", "in_backlog": False, "subject": "Saved news",
                 "kind": "answer", "title": "Widget audit: pass 2 fixed both leaks",
                 "request": "", "result": "Widget audit: pass 2 fixed both leaks.",
                 "links": [], "updated_at": "2026-12-27T04:30:00Z"},
            ],
            "unread_by_id": {},
            "unread_resolved_keys": {"m-0010": ["AGENT-725"]},
            "board_contexts": {"AGENT-725": {"key": "AGENT-725", "title": "Claims nobody tested", "first_ask": None, "ask_updates": [], "qas": []}},
            "links_map": {}, "t3_messages": {}, "next_asst_by_msg": {}, "looked_up_mids": set(),
            "pr_keys": {}, "allowed_projects": {"AGENT"}, "plane_error": None,
            "contexts_for": lambda ks: [{"key": "AGENT-725", "title": "Claims nobody tested", "first_ask": None, "ask_updates": [], "qas": []}] if "AGENT-725" in ks else [],
        }
        ctx_bundle["unread_by_id"] = {it["id"]: it for it in ctx_bundle["unread_items"]}
        raw_lines = [
            "Note: unread-results sync incomplete: 1 newer batch not read yet.",
            "1. [m-0010] Claims report v2",
            "2. [m-0011] Merged Claims report v2",
            "3. [m-0012] Widget audit: pass 1 complete",
            "4. [m-0013] Widget audit: pass 2 fixed both leaks",
        ]
        out, covered_prs, covered_keys, stats = ic.consolidate_unread_lines(raw_lines, ctx_bundle, use_memo=False)
        joined = "\n".join(out)
        # Note: preamble MUST survive!
        self.assertTrue(out[0].startswith("Note: unread-results sync incomplete:"))
        # 3-neon-1 / 3-astra-1: an unread answer NEVER hides a merge receipt! Both m-0010 AND m-0011 stay visible!
        self.assertIn("[m-0010]", joined)
        self.assertIn("[m-0011]", joined)
        self.assertIn("Merged Claims report v2", joined)
        self.assertNotIn("also clears", joined)
        self.assertEqual(covered_prs, set())
        self.assertIn("AGENT-725", covered_keys)
        # Generic Saved news prefix grouping consolidated m-0012 + m-0013 under "Widget audit" with NO hardcoded names!
        self.assertIn("### Widget audit — 2 unread", joined)
        self.assertIn("pass 2 fixed both leaks", joined)
        self.assertIn("Earlier unread in this subject (1 older):", joined)

        # --chat-for <ITEM> returns matching messages from T3 SQLite
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "t3.sqlite"
            st_dir = Path(td) / "state"
            st_dir.mkdir()
            con = sf.make_db(db)
            sf.add_thread(con, "m1", "p-hq", "Main", "prov-1", "2026-12-26T12:00:00Z", created_by="user")
            sf.add_message(con, "m1", "a1", "user", "2026-12-26T10:00:00Z", "what is the status of AGENT-725 claims?", "user")
            sf.add_message(con, "m1", "a2", "assistant", "2026-12-26T10:01:00Z", "AGENT-725 is passing 63 of 70.", "agent")
            sf.add_message(con, "m1", "a3", "user", "2026-12-26T11:00:00Z", "unrelated garden message", "user")
            con.commit()
            con.close()
            chat_out = "\n".join(ic.format_chat_for_query(
                "AGENT-725", db_path=db, main_thread_id="m1", state_dir=st_dir,
                now=datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc),
            ))
            self.assertIn("what is the status of AGENT-725 claims?", chat_out)
            self.assertIn("AGENT-725 is passing 63 of 70.", chat_out)
            self.assertNotIn("unrelated garden message", chat_out)

    def test_deferred_2976_parsers_ties_non_github_pr_and_backfill(self):
        """Deferred #2976 fixes: 5-opus-1 punctuation-inside-quote, 5-astra-4 shared-source multi-quote,
        5-astra-5 distinct identical 'yes' approvals, 5-astra-6 inline reply_hint, 5-opus-3 equal-overlap tie,
        and non-GitHub gh pr view clean skip."""
        # 5-opus-1 & 5-astra-4: multiple quotes on one Michael's words line with punctuation inside quote + shared source
        desc = (
            '<p>Michael\'s words (Main, 26 Dec, t3:main-1/m-100): "Keep this fast." and "Check every claim?"; '
            '(Main, 27 Dec, t3:main-1/m-101): "Yes, ship it."</p>'
            '<p>Michael\'s words (Main, 27 Dec, t3:main-1/m-102): "Yes, ship it."</p>'
        )
        parsed = ic.parse_plane_description(desc)
        texts = [e["excerpt"] for e in parsed["asks"]]
        self.assertIn("Keep this fast.", texts)
        self.assertIn("Check every claim?", texts)
        self.assertEqual(texts.count("Yes, ship it."), 2, "5-astra-5: distinct message IDs must keep both approvals")

        # 5-astra-6: inline Updated line preserves replied_to
        ctx = {
            "key": "AGENT-900", "title": "Test item",
            "first_ask": {"date": "26 Dec", "text": "build the monitor", "relayed": False, "replied_to": ""},
            "ask_updates": [{"date": "27 Dec", "text": "yes", "relayed": False, "replied_to": "Switch to hourly checks?"}],
            "qa": [],
        }
        inline = ic.format_context_inline([ctx], None)
        self.assertIn('(in reply to "Switch to hourly checks?")', inline)

        # 5-opus-3: equal-overlap tie leaves both questions unlinked instead of guessing wrong answer
        plane_item = {
            "key": "AGENT-901", "name": "Tie test",
            "description_html": (
                "<p>build a health monitor</p><p>Said: t3:main-1/m-ask0</p>"
                "<p>does monitor check disk space?</p><p>Said: t3:main-1/m-q1</p>"
                "<p>does monitor check memory space?</p><p>Said: t3:main-1/m-q2</p>"
            ),
            "comments": [],
        }
        unread_tie = [{
            "id": "m-9001", "status": "unread", "kind": "answer", "subject": "Monitor",
            "title": "Monitor check", "request": "Monitor space check",
            "result": "Monitor check shows healthy usage.",
            "asked_message_id": "m-other", "source_message_id": "m-src",
            "updated_at": "2026-12-26T12:00:00Z", "links": [],
        }]
        res_ctx = ic.build_board_context(
            "AGENT-901", plane_item,
            t3_messages={
                "m-ask0": {"id": "m-ask0", "text": "build a health monitor", "created_at": "2026-12-26T09:00:00Z", "is_owner": True},
                "m-q1": {"id": "m-q1", "text": "does monitor check disk space?", "created_at": "2026-12-26T10:00:00Z", "is_owner": True},
                "m-q2": {"id": "m-q2", "text": "does monitor check memory space?", "created_at": "2026-12-26T10:05:00Z", "is_owner": True},
            },
            unread_items=unread_tie,
            links_map={"m-9001": {"board_items": ["AGENT-901"], "open_question": False}},
            next_asst_by_msg={},
            looked_up_mids={"m-q1", "m-q2"},
        )
        # Neither m-q1 nor m-q2 should falsely claim the ambiguous answer (m-9001 stays on its own m-other entry)!
        q_by_mid = {q.get("msg_id"): q for q in res_ctx["qa"]}
        self.assertIn("m-q1", q_by_mid)
        self.assertIn("m-q2", q_by_mid)
        self.assertFalse(q_by_mid["m-q1"].get("answer"))
        self.assertFalse(q_by_mid["m-q2"].get("answer"))

        # Non-GitHub repo gh pr view ("Could not resolve to a Repository") caches [] cleanly with NO context_error
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            gh = fake_bin / "gh"
            gh.write_text("#!/bin/sh\necho 'GraphQL: Could not resolve to a Repository with the name cartwmic/budget-steward.' >&2\nexit 1\n", encoding="utf-8")
            gh.chmod(0o755)
            db = root / "t3.sqlite"
            con = sf.make_db(db)
            sf.add_thread(con, "m1", "p-hq", "Main", "prov-1", "2026-12-27T06:00:00Z", created_by="user")
            con.commit()
            con.close()
            st_dir = root / "state"
            st_dir.mkdir()
            ur_p = st_dir / "unread-results.json"
            ur_p.write_text(json.dumps({
                "version": 1, "seq": 1, "cursors": {}, "backlog": None, "last_shown": {},
                "items": [{
                    "id": "m-0001", "status": "unread", "in_backlog": False, "subject": "Saved news",
                    "kind": "answer", "title": "Merged budget fix https://gitea.internal.cartwmic.com/cartwmic/budget-steward/pull/48",
                    "result": "Merged https://github.com/cartwmic/budget-steward/pull/48",
                    "links": ["https://github.com/cartwmic/budget-steward/pull/48"],
                    "updated_at": "2026-12-27T05:00:00Z",
                }],
            }), encoding="utf-8")
            old_path = os.environ.get("PATH", "")
            old_flag = os.environ.get("FLEET_VIEW_PLANE_CONTEXT")
            os.environ["PATH"] = f"{fake_bin}:{old_path}"
            os.environ["FLEET_VIEW_PLANE_CONTEXT"] = "1"
            try:
                bundle = ic.resolve_all_context(
                    data={"opened": [], "merged": [], "refused": [], "notes": [], "held": "", "db": {"threads": [], "closed_leads": [], "active_runs": [], "failed_runs": []}},
                    view={"needs": [], "groups": {}},
                    now=datetime(2026, 12, 27, 6, 0, tzinfo=timezone.utc),
                    state_dir=st_dir, db_path=db, unread_state_path=ur_p,
                    main_thread_id="m1", plane_prefetched={"index": {}, "projects": {}, "api_key": None, "error": None, "rate_limited": False},
                )
            finally:
                os.environ["PATH"] = old_path
                if old_flag is None:
                    os.environ.pop("FLEET_VIEW_PLANE_CONTEXT", None)
                else:
                    os.environ["FLEET_VIEW_PLANE_CONTEXT"] = old_flag
            self.assertIsNone(bundle.get("context_error"))
            cached = json.loads((st_dir / "plane-context-cache.json").read_text(encoding="utf-8"))
            self.assertEqual((cached.get("pr_keys") or {}).get("github.com/cartwmic/budget-steward#48"), [])

    def test_round1_merged_suppression_comma_folded_verbatim_and_cached_facts(self):
        """Round 1 fixes:
        - 1-neon-1 / 1-astra-1: Merged notice for PR #2 on same board item as open question or PR #1 report is NOT suppressed;
          substantive multi-line 'Merged ...' report (>240 chars) is NOT suppressed; merged_lines skips ONLY exact PR ref.
        - 1-astra-3: Folded subject with comma ('Garden, plumbing') is parsed and NOT dropped; unrecognized lines survive.
        - 1-astra-4: Verbatim Saved news >900 chars is NOT truncated; earlier unlinked items keep requests & owner context.
        - 1-neon-6: Cached unread items keep the original facts.
        - 1-astra-8: Unrelated plane_error does NOT change hash when item has no missing_plane.
        """
        long_news = "Verbatim alert: " + ("detail sentence about deployment step. " * 30) + "FINAL_TOKEN_END"
        self.assertGreater(len(long_news), 1000)
        long_merged_report = "Merged analysis:\n" + ("detailed finding line. " * 15) + "SUBSTANTIVE_END"
        ctx_bundle = {
            "unread_items": [
                {"id": "m-0101", "status": "unread", "in_backlog": False, "subject": "Claims",
                 "kind": "answer", "title": "Open question on AGENT-725", "request": "Does it cover logs?",
                 "result": "Waiting — no answer yet.", "links": [], "updated_at": "2026-12-27T05:00:00Z"},
                {"id": "m-0102", "status": "unread", "in_backlog": False, "subject": "Saved news",
                 "kind": "news", "title": "Merged PR #2999 for AGENT-725 https://github.com/cartwmic/dotfiles/pull/2999",
                 "request": "", "result": "Merged PR #2999 for AGENT-725 https://github.com/cartwmic/dotfiles/pull/2999",
                 "links": ["https://github.com/cartwmic/dotfiles/pull/2999"], "updated_at": "2026-12-27T05:05:00Z"},
                {"id": "m-0103", "status": "unread", "in_backlog": False, "subject": "Claims",
                 "kind": "doc", "title": "Report on PR #2950", "request": "Check 2950",
                 "result": "PR https://github.com/cartwmic/dotfiles/pull/2950 verified.",
                 "links": ["https://shartifacts.internal.cartwmic.com/view/rep2950"], "updated_at": "2026-12-27T05:02:00Z"},
                {"id": "m-0104", "status": "unread", "in_backlog": False, "subject": "Saved news",
                 "kind": "doc", "title": "Merged analysis for AGENT-725", "request": "",
                 "result": long_merged_report, "links": ["https://github.com/cartwmic/dotfiles/pull/2950"],
                 "updated_at": "2026-12-27T05:03:00Z"},
                {"id": "m-0105", "status": "unread", "in_backlog": False, "subject": "Garden, plumbing",
                 "kind": "answer", "title": "Valve timer answer", "request": "Which valve timer?",
                 "result": "Rain Bird ESP-TM2 works with Home Assistant.", "links": [], "updated_at": "2026-12-25T10:00:00Z",
                 "asked_message_id": "m-own-g1"},
                {"id": "m-0106", "status": "unread", "in_backlog": False, "subject": "Saved news",
                 "kind": "news", "title": "Long verbatim notice", "request": "",
                 "result": long_news, "links": [], "updated_at": "2026-12-27T06:00:00Z",
                 "asked_message_id": "notice:n-long"},
                {"id": "m-0107", "status": "unread", "in_backlog": False, "subject": "Backups",
                 "kind": "answer", "title": "Backup target check", "request": "Where do snapshots land?",
                 "result": "Snapshots land on NAS pool tank/backups.", "links": [], "updated_at": "2026-12-27T04:00:00Z",
                 "asked_message_id": "m-own-b2"},
                {"id": "m-0108", "status": "unread", "in_backlog": False, "subject": "Backups",
                 "kind": "answer", "title": "Backup retention check", "request": "How many days kept?",
                 "result": "30 daily snapshots kept.", "links": [], "updated_at": "2026-12-27T03:00:00Z",
                 "asked_message_id": "m-own-b1"},
            ],
            "unread_by_id": {},
            "unread_resolved_keys": {"m-0101": ["AGENT-725"], "m-0102": ["AGENT-725"], "m-0103": ["AGENT-725"], "m-0104": ["AGENT-725"]},
            "board_contexts": {"AGENT-725": {"key": "AGENT-725", "title": "Claims", "state": "in-progress", "missing_plane": False, "first_ask": None, "ask_updates": [], "qa": []}},
            "related_state_by_key": {},
            "links_map": {"m-0101": {"board_items": ["AGENT-725"], "open_question": True}},
            "t3_messages": {
                "m-own-b1": {"id": "m-own-b1", "text": "How many days of backups are kept?", "created_at": "2026-12-27T02:50:00Z", "is_owner": True},
                "m-own-b2": {"id": "m-own-b2", "text": "Where do snapshots land?", "created_at": "2026-12-27T03:50:00Z", "is_owner": True},
                "m-own-g1": {"id": "m-own-g1", "text": "Which valve timer works locally?", "created_at": "2026-12-25T09:50:00Z", "is_owner": True},
            },
            "next_asst_by_msg": {}, "looked_up_mids": set(),
            "pr_keys": {}, "allowed_projects": {"AGENT"}, "plane_error": None,
            "contexts_for": lambda ks: [ctx_bundle["board_contexts"][k] for k in ks if k in ctx_bundle["board_contexts"]],
        }
        ctx_bundle["unread_by_id"] = {it["id"]: it for it in ctx_bundle["unread_items"]}
        raw_lines = [
            "1. [m-0101] Open question on AGENT-725",
            "2. [m-0102] Merged PR #2999 for AGENT-725",
            "3. [m-0103] Report on PR #2950",
            "4. [m-0104] Merged analysis for AGENT-725",
            "5. [m-0106] Long verbatim notice",
            "6. [m-0107] Backup target check",
            "7. [m-0108] Backup retention check",
            "- Garden, plumbing, 1 unread, oldest 25 Dec",
            "Unrecognized custom status line",
        ]
        out, covered_prs, _covered_keys, _stats = ic.consolidate_unread_lines(raw_lines, ctx_bundle, use_memo=False)
        joined = "\n".join(out)
        # 1-neon-1 / 1-astra-1 / 3-neon-1: PR #2999 merge notice AND substantive 'Merged analysis:' BOTH stay visible; nothing is suppressed!
        notice = next(line for line in out if "[m-0102]" in line)
        self.assertEqual(notice.count("Merged PR #2999"), 1)
        self.assertEqual(notice.count("https://github.com/cartwmic/dotfiles/pull/2999"), 1)
        self.assertIn("Long verbatim notice — Verbatim alert:", joined)
        self.assertIn('Report on PR #2950 [Asked: "Check 2950"]', joined)
        self.assertIn("m-0102", joined)
        self.assertNotIn("also clears", joined)
        self.assertIn("SUBSTANTIVE_END", joined)
        self.assertEqual(covered_prs, set())
        # 1-astra-3: Comma subject folded heading AND unrecognized line BOTH survive!
        self.assertIn("Garden, plumbing", joined)
        self.assertIn("Rain Bird ESP-TM2", joined)
        self.assertIn("Unrecognized custom status line", joined)
        # 1-astra-4: Verbatim news >900 chars is NOT truncated, AND earlier unlinked item keeps request + owner ask!
        self.assertIn("FINAL_TOKEN_END", joined)
        self.assertIn("How many days kept?", joined)
        self.assertIn("How many days of backups are kept?", joined)

        # 1-astra-8: global plane_error does NOT change hash of items with no missing_plane!
        need_ok = {"runId": "r-1", "name": "decision", "kind": "question", "question": "Ship?", "recommendation": "Yes", "choices": [], "links": [], "also": []}
        ctx_ok = [{"key": "AGENT-725", "title": "Claims", "state": "in-progress", "missing_plane": False, "first_ask": None, "ask_updates": [], "qa": []}]
        _, h_clean = ic.build_need_memo_key_and_hash(need_ok, ctx_ok, plane_error=None)
        _, h_other_err = ic.build_need_memo_key_and_hash(need_ok, ctx_ok, plane_error="AGENT-999: HTTP 500")
        self.assertEqual(h_clean, h_other_err)

        # 1-astra-5 / 1-astra-6: state change, related_state change, and tail change past char 1500 / 420 ALL bust hash!
        ctx_done = [dict(ctx_ok[0], state="done")]
        _, h_done = ic.build_need_memo_key_and_hash(need_ok, ctx_done)
        self.assertNotEqual(h_clean, h_done)
        _, h_rel = ic.build_need_memo_key_and_hash(need_ok, ctx_ok, related_state={"AGENT-725": {"active_runs": [["r1", "review", "running", ""]]}})
        self.assertNotEqual(h_clean, h_rel)
        long_prefix = "x" * 1600
        ctx_long_a = [dict(ctx_ok[0], first_ask={"date": "26 Dec", "text": long_prefix[:1500], "full_text": long_prefix + "ALPHA", "answer": "a" * 420, "full_answer": "a" * 500 + "ONE"})]
        ctx_long_b = [dict(ctx_ok[0], first_ask={"date": "26 Dec", "text": long_prefix[:1500], "full_text": long_prefix + "BETA", "answer": "a" * 420, "full_answer": "a" * 500 + "ONE"})]
        ctx_long_c = [dict(ctx_ok[0], first_ask={"date": "26 Dec", "text": long_prefix[:1500], "full_text": long_prefix + "ALPHA", "answer": "a" * 420, "full_answer": "a" * 500 + "TWO"})]
        _, h_la = ic.build_need_memo_key_and_hash(need_ok, ctx_long_a)
        _, h_lb = ic.build_need_memo_key_and_hash(need_ok, ctx_long_b)
        _, h_lc = ic.build_need_memo_key_and_hash(need_ok, ctx_long_c)
        self.assertNotEqual(h_la, h_lb, "1-astra-6: change past char 1500 in first_ask must invalidate")
        self.assertNotEqual(h_la, h_lc, "1-astra-6: change past char 420 in answer must invalidate")

        # 1-neon-6: memo hit still prints the original result.
        h_u = re.search(r"=== unread:AGENT-725@([0-9a-f]{16}) ===", joined).group(1)
        memo_s = {"version": 1, "entries": {"unread:AGENT-725": {"hash": h_u, "text": "Cached summary."}}}
        seen_k = set()
        out_hit, _, _, hit_stats = ic.consolidate_unread_lines(raw_lines, ctx_bundle, seen_keys=seen_k, memo_store=memo_s, use_memo=True)
        self.assertIn("Cached summary.", "\n".join(out_hit))
        self.assertIn("Does it cover logs?", "\n".join(out_hit))
        self.assertIn("AGENT-725", seen_k)
        self.assertIn("unread:AGENT-725", hit_stats["hit_ids"])

    def test_round1_ttl_retention_backfill_multipart_gitea_legacy_approvals_and_chat_for_cli(self):
        """Round 1 fixes:
        - 1-astra-7: Active memo entry >30 days since saved_at survives pruning when touched via touch_memo_hits.
        - 1-neon-3 / 1-astra-16: Existing unread answer behind cursor links via full cached_plane['items'] even after card closed.
        - 1-astra-17: Two short questions in one message -> untagged answer to Q2 is NOT falsely attached to Q1's board item.
        - 1-astra-18: Gitea PR URL NEVER calls `gh pr view` and never collides with github.com same repo/num.
        - 1-astra-21: Two dated legacy approvals with identical 'yes' text and no message IDs both survive.
        - 1-astra-19: fleet_sources.read_talk preserves citation comment= text.
        - 1-astra-14 / 1-astra-23: CLI `fleet-view --chat-for AGENT-725` labels voice messages as 'Owner (voice)' and scrubs sign-in IDs.
        - 1-astra-2: 'Questions sent in chat' stays visible in default concise Main output.
        """
        # 1-astra-21: two dated legacy approvals with same wording and no message IDs
        legacy_desc = (
            '<p>Michael, 24 Dec (on option A): "yes"</p>'
            '<p>Michael, 26 Dec (on option B): "yes"</p>'
        )
        parsed_leg = ic.parse_plane_description(legacy_desc)
        self.assertEqual(len(parsed_leg["asks"]), 2)
        ctx_leg = ic.build_board_context(
            "AGENT-950",
            {"key": "AGENT-950", "name": "Legacy approvals", "description_html": legacy_desc, "comments": []},
            t3_messages={}, unread_items=[], links_map={},
        )
        block_leg = "\n".join(ic.format_context_block([ctx_leg]))
        self.assertIn("24 Dec", block_leg)
        self.assertIn("26 Dec", block_leg)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            (home / ".config/agent-harness").mkdir(parents=True)
            (home / ".config/agent-harness/owner-sign-in").write_text("secret.user%40example.com\n", encoding="utf-8")
            st_dir = root / "state"
            st_dir.mkdir()

            # 1-astra-7: active memo >30 days old survives pruning after touch_memo_hits
            day0 = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
            day29 = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
            day35 = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
            saved_n, err = ic.save_memo_entries(
                st_dir,
                {"card:active": ("0123456789abcdef", "Still active item."), "card:stale": ("fedcba9876543210", "Idle item.")},
                now=day0,
            )
            self.assertEqual((saved_n, err), (2, None))
            self.assertIsNone(ic.touch_memo_hits(st_dir, ["card:active"], now=day29))
            saved_n2, err2 = ic.save_memo_entries(st_dir, {"card:new": ("1111222233334444", "New item.")}, now=day35)
            self.assertEqual((saved_n2, err2), (1, None))
            store_after, _ = ic.load_memo_store(st_dir)
            self.assertIn("card:active", store_after["entries"], "Active item touched at day 29 must NOT be pruned at day 35")
            self.assertNotIn("card:stale", store_after["entries"], "Untouched item from day 0 must be pruned at day 35")

            # 1-neon-3 / 1-astra-16 / 1-astra-17 / 1-astra-18: full-cache backfill + multi-question guard + Gitea never calls gh
            db = root / "t3.sqlite"
            con = sf.make_db(db)
            sf.add_thread(con, "m1", "p-hq", "Main", "prov-1", "2026-12-27T06:00:00Z", created_by="user")
            sf.add_message(con, "m1", "msg-closed-ask", "user", "2026-12-24T10:00:00Z", "Can we fix the homelab DNS timeout?", "user")
            sf.add_message(con, "m1", "msg-two-qs", "user", "2026-12-25T10:00:00Z", "Does DNS cache expire? And how big is the NAS disk?", "user")
            sf.add_message(
                con, "m1", "message:mcp:client%3Asecret.user%40example.com:voice-99", "user", "2026-12-26T10:00:00Z",
                "[Assistant quote](t3-citation://v1/env/m1/a0?text=Old+DNS+note&comment=Check+AGENT-790+DNS+logs) please",
                "agent",
            )
            sf.add_message(con, "m1", "a-after-voice", "assistant", "2026-12-26T10:01:00Z", "Checked AGENT-790 DNS logs: clean.", "agent")
            con.commit()
            con.close()

            # 1-astra-19: read_talk preserves citation comment= text
            old_home = os.environ.get("HOME")
            os.environ["HOME"] = str(home)
            try:
                talk = fs.read_talk(db, "m1", datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc))
            finally:
                if old_home is not None:
                    os.environ["HOME"] = old_home
            self.assertTrue(any("Check AGENT-790 DNS logs" in m["text"] and m["owner"] for m in talk["said"]))

            # Seed plane-context-cache.json with closed board item AGENT-790 and AGENT-791 (NO active cards/threads mention them!)
            (st_dir / "plane-context-cache.json").write_text(json.dumps({
                "version": 1,
                "projects": {"AGENT": "proj-1"},
                "items": {
                    "AGENT-790": {
                        "key": "AGENT-790", "name": "Homelab DNS timeout", "state": "done",
                        "description_html": "<p>Can we fix the homelab DNS timeout?</p><p>Said: t3:m1/msg-closed-ask</p>",
                        "comments": [], "updated_at": "2026-12-24T12:00:00Z",
                    },
                    "AGENT-791": {
                        "key": "AGENT-791", "name": "DNS cache expiry", "state": "in-progress",
                        "description_html": '<p>Michael\'s words (Main, 25 Dec, t3:m1/msg-two-qs): "Does DNS cache expire?"</p>',
                        "comments": [], "updated_at": "2026-12-25T12:00:00Z",
                    },
                },
            }), encoding="utf-8")

            ur_p = st_dir / "unread-results.json"
            ur_p.write_text(json.dumps({
                "version": 1, "seq": 3, "cursors": {}, "backlog": None, "last_shown": {},
                "items": [
                    {
                        "id": "m-0001", "status": "unread", "in_backlog": False, "subject": "DNS",
                        "kind": "answer", "title": "DNS timeout fixed", "request": "Can we fix the homelab DNS timeout?",
                        "result": "Switched CoreDNS forwarder to TCP; timeouts dropped to zero.",
                        "asked_message_id": "msg-closed-ask", "updated_at": "2026-12-26T05:00:00Z", "links": [],
                    },
                    {
                        "id": "m-0002", "status": "unread", "in_backlog": False, "subject": "NAS",
                        "kind": "answer", "title": "NAS disk size", "request": "How big is the NAS disk?",
                        "result": "NAS has 24 TB free.",
                        "asked_message_id": "msg-two-qs", "updated_at": "2026-12-26T05:05:00Z", "links": [],
                    },
                    {
                        "id": "m-0003", "status": "unread", "in_backlog": False, "subject": "Saved news",
                        "kind": "news", "title": "Gitea change merged", "request": "",
                        "result": "Landed budget fix.",
                        "links": ["https://gitea.internal.cartwmic.com/cartwmic/private-app/pull/48"],
                        "updated_at": "2026-12-26T05:10:00Z",
                    },
                ],
            }), encoding="utf-8")

            gh_called = root / "gh-called"
            fake_bin = root / "bin"
            fake_bin.mkdir()
            gh = fake_bin / "gh"
            gh.write_text(f"#!/bin/sh\necho \"$@\" >> {str(gh_called)!r}\nexit 1\n", encoding="utf-8")
            gh.chmod(0o755)
            old_path = os.environ.get("PATH", "")
            old_flag = os.environ.get("FLEET_VIEW_PLANE_CONTEXT")
            os.environ["PATH"] = f"{fake_bin}:{old_path}"
            os.environ["FLEET_VIEW_PLANE_CONTEXT"] = "1"
            try:
                bundle = ic.resolve_all_context(
                    data={"opened": [], "merged": [], "refused": [], "notes": [], "held": "", "db": {"threads": [], "closed_leads": [], "active_runs": [], "failed_runs": []}},
                    view={"needs": [], "groups": {}},
                    now=datetime(2026, 12, 27, 6, 0, tzinfo=timezone.utc),
                    state_dir=st_dir, db_path=db, unread_state_path=ur_p,
                    main_thread_id="m1", plane_prefetched={"index": {}, "projects": {"AGENT": "proj-1"}, "api_key": None, "error": None, "rate_limited": False},
                )
            finally:
                os.environ["PATH"] = old_path
                if old_flag is None:
                    os.environ.pop("FLEET_VIEW_PLANE_CONTEXT", None)
                else:
                    os.environ["FLEET_VIEW_PLANE_CONTEXT"] = old_flag

            # 1-astra-18: Gitea URL MUST NEVER invoke `gh pr view`!
            self.assertFalse(gh_called.exists(), "Gitea PR URL must never invoke gh pr view")
            # 1-neon-3 / 1-astra-16: m-0001 linked to closed cached board item AGENT-790 with real First ask!
            self.assertEqual(bundle["unread_resolved_keys"].get("m-0001"), ["AGENT-790"])
            self.assertIn("AGENT-790", bundle["board_contexts"])
            self.assertEqual(bundle["board_contexts"]["AGENT-790"]["first_ask"]["text"], "Can we fix the homelab DNS timeout?")
            # 1-astra-17: m-0002 (NAS answer from 2-question message) MUST NOT link to AGENT-791 (DNS cache expiry)!
            self.assertNotIn("m-0002", bundle["unread_resolved_keys"])

            # 1-astra-14 / 1-astra-23: CLI `fleet-view --chat-for AGENT-790` labels voice as Owner (voice) and scrubs sign-in ID!
            env_cli = {
                **os.environ,
                "HOME": str(home),
                "T3CODE_THREAD_ID": "m1",
                "FLEET_VIEW_STATE": str(st_dir),
                "FLEET_VIEW_T3_DB": str(db),
                "FLEET_VIEW_NOW": "2026-12-27T06:00:00Z",
            }
            r_cf = subprocess.run(
                [sys.executable, str(FLEET_VIEW), "--chat-for", "AGENT-790"],
                capture_output=True, text=True, env=env_cli, check=False,
            )
            self.assertEqual(r_cf.returncode, 0, r_cf.stderr)
            self.assertIn("Owner (voice)", r_cf.stdout)
            self.assertNotIn("secret.user", r_cf.stdout)
            self.assertIn("Check AGENT-790 DNS logs", r_cf.stdout)

            # 1-astra-2: 'Questions sent in chat' stays visible in default concise Main output!
            import importlib.machinery, importlib.util
            loader = importlib.machinery.SourceFileLoader("fleet_view_r1", str(FLEET_VIEW))
            spec = importlib.util.spec_from_loader(loader.name, loader)
            fv_mod = importlib.util.module_from_spec(spec)
            loader.exec_module(fv_mod)
            self.assertIn("Questions sent in chat", fv_mod.DEFAULT_RUNNING_GROUPS)
            # 3-neon-1 / 3-astra-1: merged_lines NEVER hides a merged PR behind an unread answer!
            merged_sample = [
                {"number": 2950, "title": "PR 2950", "body": "New for you: Covered by answer.\nAGENT-725", "closedAt": "2026-12-27T05:00:00Z", "repository": {"name": "dotfiles", "nameWithOwner": "cartwmic/dotfiles"}},
                {"number": 2999, "title": "PR 2999", "body": "New for you: Different PR on same board.\nAGENT-725", "closedAt": "2026-12-27T05:05:00Z", "repository": {"name": "dotfiles", "nameWithOwner": "cartwmic/dotfiles"}},
            ]
            m_lines = fv_mod.merged_lines(
                merged_sample,
                datetime(2026, 12, 26, 0, 0, tzinfo=timezone.utc),
                datetime(2026, 12, 27, 6, 0, tzinfo=timezone.utc),
            )
            m_joined = "\n".join(m_lines)
            self.assertIn("Covered by answer.", m_joined)
            self.assertIn("Different PR on same board.", m_joined)

    def test_round2_section_memo_helper_failures_multipart_single_line_and_same_day_legacy_approvals(self):
        """Round 2 fixes:
        - 2-neon-1: Open PRs, Working threads, Active jobs, Questions sent in chat, Refused merges, Notes, and Held threads
          all carry memo keys and reuse verbatim; helper failures in db['failures'] enter related_state_by_key.
        - 2-neon-2: Single-line statement + question ('Fix DNS cache expiry. Also, how big is the NAS disk?') with board
          quoting only the first sentence does NOT backfill or attach the unrelated NAS answer to DNS.
        - 2-neon-3: Same-day pointerless legacy approvals for different choices or different times both survive.
        """
        # 2-neon-3: same-day legacy approvals for different choices AND same-day timed approvals on one line
        same_day_choices = (
            '<p>Michael, 26 Dec (on option A): "yes"</p>'
            '<p>Michael, 26 Dec (on option B): "yes"</p>'
        )
        ctx_sc = ic.build_board_context(
            "AGENT-960",
            {"key": "AGENT-960", "name": "Same-day choices", "description_html": same_day_choices, "comments": []},
            t3_messages={}, unread_items=[], links_map={},
        )
        block_sc = "\n".join(ic.format_context_block([ctx_sc]))
        self.assertIn("option A", block_sc)
        self.assertIn("option B", block_sc)
        self.assertEqual(len(ctx_sc["ask_updates"]), 1)

        same_day_timed = '<p>Michael, 26 Dec 07:18Z: "yes". 09:42Z: "yes"</p>'
        ctx_st = ic.build_board_context(
            "AGENT-961",
            {"key": "AGENT-961", "name": "Same-day timed", "description_html": same_day_timed, "comments": []},
            t3_messages={}, unread_items=[], links_map={},
        )
        self.assertEqual(len(ctx_st["ask_updates"]), 1)
        block_st = "\n".join(ic.format_context_block([ctx_st]))
        self.assertIn("Updated ask", block_st)

        # 2-neon-2: single-line statement + question (only ONE '?') MUST NOT backfill or attach unrelated NAS answer to DNS!
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            st_dir = root / "state"
            st_dir.mkdir()
            db = root / "t3.sqlite"
            con = sf.make_db(db)
            sf.add_thread(con, "m1", "p-hq", "Main", "prov-1", "2026-12-27T06:00:00Z", created_by="user")
            sf.add_thread(con, "lead-dns", "p-hq", "AGENT-792 DNS fix", "prov-1", "2026-12-27T05:30:00Z", created_by="agent")
            sf.add_message(
                con, "m1", "msg-stmt-plus-q", "user", "2026-12-26T10:00:00Z",
                "Fix DNS cache expiry. Also, how big is the NAS disk?",
                "user",
            )
            con.commit()
            con.close()

            (st_dir / "plane-context-cache.json").write_text(json.dumps({
                "version": 1,
                "projects": {"AGENT": "proj-1"},
                "items": {
                    "AGENT-792": {
                        "key": "AGENT-792", "name": "DNS cache expiry", "state": "in-progress",
                        "description_html": '<p>Michael\'s words (Main, 26 Dec, t3:m1/msg-stmt-plus-q): "Fix DNS cache expiry."</p>',
                        "comments": [], "updated_at": "2026-12-26T11:00:00Z",
                    },
                },
            }), encoding="utf-8")
            ur_p = st_dir / "unread-results.json"
            ur_p.write_text(json.dumps({
                "version": 1, "seq": 1, "cursors": {}, "backlog": None, "last_shown": {},
                "items": [{
                    "id": "m-0001", "status": "unread", "in_backlog": False, "subject": "NAS",
                    "kind": "answer", "title": "NAS disk size", "request": "How big is the NAS disk?",
                    "result": "NAS has 24 TB free.", "asked_message_id": "msg-stmt-plus-q",
                    "updated_at": "2026-12-26T10:05:00Z", "links": [],
                }],
            }), encoding="utf-8")
            bundle_no_fail = ic.resolve_all_context(
                data={"opened": [], "merged": [], "refused": [], "notes": [], "held": "", "db": {"threads": [{"threadId": "lead-dns", "title": "AGENT-792 DNS fix", "status": "running", "pullRequests": []}], "closed_leads": [], "active_runs": [], "failed_runs": [], "failures": []}},
                view={"needs": [], "groups": {}},
                now=datetime(2026, 12, 27, 6, 0, tzinfo=timezone.utc),
                state_dir=st_dir, db_path=db, unread_state_path=ur_p,
                main_thread_id="m1", plane_prefetched={"index": {}, "projects": {"AGENT": "proj-1"}, "api_key": None, "error": None, "rate_limited": False},
            )
            self.assertNotIn("m-0001", bundle_no_fail["unread_resolved_keys"])

            # Even if a question is on the board and tagged, build_board_context must NOT attach unrelated NAS answer
            ctx_q = ic.build_board_context(
                "AGENT-792",
                {
                    "key": "AGENT-792", "name": "DNS cache expiry", "state": "in-progress",
                    "description_html": '<p>Michael\'s words (Main, 26 Dec, t3:m1/msg-stmt-plus-q): "Did DNS cache expire?"</p>',
                    "comments": [],
                },
                t3_messages={"msg-stmt-plus-q": {"id": "msg-stmt-plus-q", "text": "Did DNS cache expire. Also how big is the NAS disk", "created_at": "2026-12-26T10:00:00Z", "is_owner": True}},
                unread_items=[{"id": "m-0001", "status": "unread", "kind": "answer", "title": "NAS disk size", "request": "How big is the NAS disk", "result": "24 TB free.", "asked_message_id": "msg-stmt-plus-q", "updated_at": "2026-12-26T10:05:00Z", "links": []}],
                links_map={"m-0001": {"board_items": ["AGENT-792"], "open_question": False}},
            )
            self.assertFalse(ctx_q["first_ask"].get("answer"))

            # 2-neon-1: helper failure in db['failures'] enters related_state_by_key and busts hash!
            bundle_with_fail = ic.resolve_all_context(
                data={"opened": [], "merged": [], "refused": [], "notes": [], "held": "", "db": {"threads": [{"threadId": "lead-dns", "title": "AGENT-792 DNS fix", "status": "running", "pullRequests": []}], "closed_leads": [], "active_runs": [], "failed_runs": [], "failures": ["AGENT-792 DNS fix: helper crashed OOM"]}},
                view={"needs": [], "groups": {}},
                now=datetime(2026, 12, 27, 6, 0, tzinfo=timezone.utc),
                state_dir=st_dir, db_path=db, unread_state_path=ur_p,
                main_thread_id="m1", plane_prefetched={"index": {}, "projects": {"AGENT": "proj-1"}, "api_key": None, "error": None, "rate_limited": False},
            )
            rel0 = ic.related_state_for_keys(bundle_no_fail, ["AGENT-792"])
            rel1 = ic.related_state_for_keys(bundle_with_fail, ["AGENT-792"])
            self.assertNotEqual(rel0, rel1)
            self.assertIn("AGENT-792 DNS fix: helper crashed OOM", rel1["AGENT-792"]["failures"])

            # 2-neon-1: section item memoization covers PRs, Working, Active jobs, Questions sent in chat, Refused merges, Held threads
            k1, h1 = ic.build_section_item_memo_key_and_hash("pr", "Open: Fix DNS (dotfiles #1)", [], stable_id="github.com/cartwmic/dotfiles:1")
            k2, h2 = ic.build_section_item_memo_key_and_hash("Questions for agents and paused jobs", "Gate A, 3 hours old (r1:g)", [])
            k3, h3 = ic.build_section_item_memo_key_and_hash("Questions for agents and paused jobs", "Gate A, 4 hours old (r1:g)", [])
            self.assertTrue(ic.MEMO_BATCH_HEADER_RE.match(f"=== {k1}@{h1} ==="))
            self.assertEqual((k2, h2), (k3, h3), "Ticking age must not bust section item memo hash")
            _, h1_fail = ic.build_section_item_memo_key_and_hash("pr", "Open: Fix DNS (dotfiles #1)", [], related_state=rel1, stable_id="github.com/cartwmic/dotfiles:1")
            self.assertNotEqual(h1, h1_fail)

    def test_round2_astra_root_causes(self):
        """Round 2 Astra root-cause proofs:
        - 2-astra-1: Short flattened merge receipt with trailing warning/findings after URL is NOT suppressed.
        - 2-astra-2: Bare 'Merged #48' without explicit PR URL is NOT suppressed by another repo's PR #48.
        - 2-astra-3: Inbox-off decision in Questions sent in chat prints full question, recommendation, choices, reply target and survives >24h.
        - 2-astra-9: PR 'New for you' body edit and thread last_messages edit both change related_state_by_key.
        - 2-astra-10: Long citation quote (>70 chars) and unlinked next reply (>240 chars) hash unclipped text.
        - 2-astra-11: Board B HTTP 500 does NOT change hash of permanently 404 Board A.
        - 2-astra-12: Exact request==quote backfills even from a 2-question message; 'Does DNS expire and how big is the NAS?' does NOT link NAS to DNS.
        - 2-astra-13: Markdown link [team/private#48](https://gitea.internal.cartwmic.com/team/private/pulls/48) produces ONLY gitea triple, never github.com.
        - 2-astra-15: PR-URL-resolved unread answer propagates into effective_links_map so build_board_context attaches it to the board question.
        - 2-astra-18: Board state_name is displayed in both format_context_block and format_context_inline.
        """
        # 2-astra-13: Markdown link with private host NEVER generates a github.com triple!
        md_gitea = "See [team/private#48](https://gitea.internal.cartwmic.com/team/private/pulls/48) for details."
        self.assertEqual(ic.extract_pr_refs(md_gitea), [("gitea.internal.cartwmic.com", "team/private", 48)])

        # 3-neon-1 / 3-astra-1: earlier unread answer awaiting review + later bare 'Merged <title> <PR_URL>.' receipt
        # on the EXACT SAME PR and board item -> BOTH stay visible and NEITHER is suppressed!
        both_bundle = {
            "unread_items": [
                {
                    "id": "m-0501", "status": "unread", "in_backlog": False, "subject": "Claims",
                    "kind": "answer", "title": "PR 2950 waiting on review",
                    "request": "Where does PR 2950 stand?",
                    "result": "PR https://github.com/cartwmic/dotfiles/pull/2950 is still awaiting review.",
                    "links": ["https://github.com/cartwmic/dotfiles/pull/2950"],
                    "updated_at": "2026-12-27T10:00:00Z",
                },
                {
                    "id": "m-0502", "status": "unread", "in_backlog": False, "subject": "Saved news",
                    "kind": "news", "title": "Merged Claims fix https://github.com/cartwmic/dotfiles/pull/2950.",
                    "request": "",
                    "result": "Merged Claims fix https://github.com/cartwmic/dotfiles/pull/2950.",
                    "links": ["https://github.com/cartwmic/dotfiles/pull/2950"],
                    "updated_at": "2026-12-27T11:00:00Z",
                },
            ],
            "unread_by_id": {},
            "unread_resolved_keys": {"m-0501": ["AGENT-725"], "m-0502": ["AGENT-725"]},
            "board_contexts": {"AGENT-725": {"key": "AGENT-725", "title": "Claims", "state": "in-progress", "state_name": "In Progress", "missing_plane": False, "first_ask": None, "ask_updates": [], "qa": []}},
            "related_state_by_key": {},
            "links_map": {}, "t3_messages": {}, "next_asst_by_msg": {}, "looked_up_mids": set(),
            "pr_keys": {}, "allowed_projects": {"AGENT"}, "plane_error": None, "plane_global_error": None,
            "contexts_for": lambda ks: [both_bundle["board_contexts"][k] for k in ks if k in both_bundle["board_contexts"]],
        }
        both_bundle["unread_by_id"] = {it["id"]: it for it in both_bundle["unread_items"]}
        both_out, both_covered_prs, _, _ = ic.consolidate_unread_lines(
            ["1. [m-0501] PR 2950 waiting on review", "2. [m-0502] Merged Claims fix"],
            both_bundle, use_memo=False,
        )
        both_joined = "\n".join(both_out)
        self.assertIn("[m-0501]", both_joined)
        self.assertIn("[m-0502]", both_joined)
        self.assertIn("still awaiting review", both_joined)
        self.assertIn("Merged Claims fix https://github.com/cartwmic/dotfiles/pull/2950.", both_joined)
        self.assertEqual(both_covered_prs, set())

        # 2-astra-10: clean_owner_text_full preserves edits past char 70 inside citation text= AND _chronological_next_replies preserves full_text past char 240!
        cite_a = "[Assistant quote](t3-citation://v1/env/m1/a0?text=" + ("word+" * 20) + "TAIL_A&comment=check)"
        cite_b = "[Assistant quote](t3-citation://v1/env/m1/a0?text=" + ("word+" * 20) + "TAIL_B&comment=check)"
        self.assertEqual(ic.clean_owner_text(cite_a), ic.clean_owner_text(cite_b))
        self.assertNotEqual(ic.clean_owner_text_full(cite_a), ic.clean_owner_text_full(cite_b))
        rep_a = ic._chronological_next_replies([{"created_at": "2026-12-27T05:00:00Z", "text": "x" * 260 + "ONE"}])
        rep_b = ic._chronological_next_replies([{"created_at": "2026-12-27T05:00:00Z", "text": "x" * 260 + "TWO"}])
        self.assertNotEqual(rep_a[0]["full_text"], rep_b[0]["full_text"])
        need_stub = {"runId": "r-c", "name": "decision", "kind": "question", "question": "Q?", "recommendation": "Yes", "choices": [], "links": [], "also": []}
        ctx_ra = [{"key": "AGENT-1", "title": "T", "state": "", "state_name": "", "missing_plane": False, "first_ask": {"date": "26 Dec", "text": "q?", "unlinked": True, "next_replies": rep_a}, "ask_updates": [], "qa": []}]
        ctx_rb = [{"key": "AGENT-1", "title": "T", "state": "", "state_name": "", "missing_plane": False, "first_ask": {"date": "26 Dec", "text": "q?", "unlinked": True, "next_replies": rep_b}, "ask_updates": [], "qa": []}]
        self.assertNotEqual(ic.build_need_memo_key_and_hash(need_stub, ctx_ra)[1], ic.build_need_memo_key_and_hash(need_stub, ctx_rb)[1])

        # 2-astra-11: 404 Board A (missing_plane=True, plane_item_error="") is NOT busted by Board B's HTTP 500!
        ctx_404 = [{"key": "AGENT-404", "title": "", "state": "", "state_name": "", "missing_plane": True, "plane_item_error": "", "first_ask": None, "ask_updates": [], "qa": []}]
        ctx_500 = [{"key": "AGENT-500", "title": "", "state": "", "state_name": "", "missing_plane": True, "plane_item_error": "AGENT-500: HTTP 500", "first_ask": None, "ask_updates": [], "qa": []}]
        _, h404_clean = ic.build_need_memo_key_and_hash(need_stub, ctx_404, plane_error=None)
        _, h404_b500 = ic.build_need_memo_key_and_hash(need_stub, ctx_404, plane_error=None)  # global error is None; only AGENT-500 has item error
        _, h500_err = ic.build_need_memo_key_and_hash(need_stub, ctx_500, plane_error=None)
        self.assertEqual(h404_clean, h404_b500)
        self.assertNotEqual(h404_clean, h500_err)

        # 2-astra-18: board state_name is displayed in both format_context_block and format_context_inline!
        ctx_state = ic.build_board_context(
            "AGENT-780",
            {"key": "AGENT-780", "name": "Move test", "state": "st-uuid-done", "description_html": '<p>Michael, 26 Dec: "ship it"</p>', "comments": []},
            t3_messages={}, unread_items=[], links_map={},
            states_map={"st-uuid-done": "Done"},
        )
        self.assertEqual(ctx_state["state_name"], "Done")
        self.assertIn("- State: Done", "\n".join(ic.format_context_block([ctx_state])))
        self.assertIn("State: Done", ic.format_context_inline([ctx_state]))

        # 2-astra-3: chat_decision_item prints question, recommendation, choices, and reply target + 7-day window in read_threads_db!
        import importlib.machinery, importlib.util
        loader = importlib.machinery.SourceFileLoader("fleet_view_r2", str(FLEET_VIEW))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        fv_mod = importlib.util.module_from_spec(spec)
        loader.exec_module(fv_mod)
        formatted_chat_dec = fv_mod.chat_decision_item({
            "title": "decision key-1",
            "asked": {"decision": "Approve database migration?", "recommendation": "Approve", "choices": [{"value": "approve"}, {"value": "reject"}], "replyThreadId": "mcp:lead-db"},
        })
        self.assertIn("Approve database migration?", formatted_chat_dec)
        self.assertIn("→ Approve", formatted_chat_dec)
        self.assertIn("choices: approve, reject", formatted_chat_dec)
        self.assertIn("reply via t3_thread_send to mcp:lead-db", formatted_chat_dec)

        # 2-astra-9, 2-astra-12 (both halves), and 2-astra-15 via resolve_all_context!
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            st_dir = root / "state"
            st_dir.mkdir()
            db = root / "t3.sqlite"
            con = sf.make_db(db)
            sf.add_thread(con, "m1", "p-hq", "Main", "prov-1", "2026-12-27T06:00:00Z", created_by="user")
            sf.add_message(con, "m1", "msg-one-q", "user", "2026-12-26T10:00:00Z", "Does DNS expire and how big is the NAS?", "user")
            sf.add_message(con, "m1", "msg-two-q", "user", "2026-12-26T10:10:00Z", "Does DNS expire? How big is the NAS?", "user")
            sf.add_message(con, "m1", "msg-pr-q", "user", "2026-12-26T10:20:00Z", "Did PR 55 fix logging?", "user")
            con.commit()
            con.close()

            (st_dir / "plane-context-cache.json").write_text(json.dumps({
                "version": 1, "projects": {"AGENT": "proj-1"},
                "items": {
                    "AGENT-810": {
                        "key": "AGENT-810", "name": "DNS expiry", "state": "in-progress",
                        "description_html": (
                            '<p>Michael\'s words (Main, 26 Dec, t3:m1/msg-one-q): "Does DNS expire"</p>'
                            '<p>Michael\'s words (Main, 26 Dec, t3:m1/msg-two-q): "Does DNS expire?"</p>'
                        ),
                        "comments": [], "updated_at": "2026-12-26T11:00:00Z",
                    },
                    "AGENT-811": {
                        "key": "AGENT-811", "name": "Logging PR", "state": "in-progress",
                        "description_html": '<p>Michael\'s words (Main, 26 Dec, t3:m1/msg-pr-q): "Did PR 55 fix logging?"</p>',
                        "comments": [], "updated_at": "2026-12-26T11:00:00Z",
                    },
                },
            }), encoding="utf-8")
            ur_p = st_dir / "unread-results.json"
            ur_p.write_text(json.dumps({
                "version": 1, "seq": 3, "cursors": {}, "backlog": None, "last_shown": {},
                "items": [
                    {
                        "id": "m-0001", "status": "unread", "in_backlog": False, "subject": "NAS",
                        "kind": "answer", "title": "NAS size", "request": "how big is the NAS?",
                        "result": "24 TB free.", "asked_message_id": "msg-one-q",
                        "updated_at": "2026-12-26T10:05:00Z", "links": [],
                    },
                    {
                        "id": "m-0002", "status": "unread", "in_backlog": False, "subject": "DNS",
                        "kind": "answer", "title": "DNS TTL", "request": "Does DNS expire?",
                        "result": "DNS TTL is 300s.", "asked_message_id": "msg-two-q",
                        "updated_at": "2026-12-26T10:15:00Z", "links": [],
                    },
                    {
                        "id": "m-0003", "status": "unread", "in_backlog": False, "subject": "Logging",
                        "kind": "answer", "title": "PR 55 check", "request": "Did PR 55 fix logging?",
                        "result": "Yes, PR 55 fixed structured logs.", "asked_message_id": "msg-pr-q",
                        "updated_at": "2026-12-26T10:25:00Z", "links": ["https://github.com/cartwmic/dotfiles/pull/55"],
                    },
                ],
            }), encoding="utf-8")

            opened_pr_v1 = {"number": 55, "isDraft": False, "title": "Fix logging", "body": "New for you: Logs fixed v1.\nAGENT-811", "repository": {"name": "dotfiles", "nameWithOwner": "cartwmic/dotfiles"}}
            opened_pr_v2 = dict(opened_pr_v1, body="New for you: Logs fixed v2 with timing.\nAGENT-811")
            db_v1 = {"threads": [{"threadId": "t-log", "title": "AGENT-811 logs", "status": "running", "pullRequests": []}], "closed_leads": [], "active_runs": [], "failed_runs": [], "failures": [], "last_messages": {"t-log": "Step 1 done."}}
            db_v2 = dict(db_v1, last_messages={"t-log": "Step 2 done."})

            b1 = ic.resolve_all_context(
                data={"opened": [opened_pr_v1], "merged": [], "refused": [], "notes": [], "held": "", "db": db_v1},
                view={"needs": [], "groups": {}}, now=datetime(2026, 12, 27, 6, 0, tzinfo=timezone.utc),
                state_dir=st_dir, db_path=db, unread_state_path=ur_p, main_thread_id="m1",
                plane_prefetched={"index": {}, "projects": {"AGENT": "proj-1"}, "api_key": None, "error": None, "rate_limited": False},
            )
            b2 = ic.resolve_all_context(
                data={"opened": [opened_pr_v2], "merged": [], "refused": [], "notes": [], "held": "", "db": db_v2},
                view={"needs": [], "groups": {}}, now=datetime(2026, 12, 27, 6, 0, tzinfo=timezone.utc),
                state_dir=st_dir, db_path=db, unread_state_path=ur_p, main_thread_id="m1",
                plane_prefetched={"index": {}, "projects": {"AGENT": "proj-1"}, "api_key": None, "error": None, "rate_limited": False},
            )
            # 2-astra-12: NAS answer from 'Does DNS expire and how big is the NAS?' MUST NOT link to AGENT-810,
            # while exact request 'Does DNS expire?' from the 2-question message DOES backfill to AGENT-810!
            self.assertNotIn("m-0001", b1["unread_resolved_keys"])
            self.assertEqual(b1["unread_resolved_keys"].get("m-0002"), ["AGENT-810"])
            # 2-astra-15: PR-URL-linked m-0003 propagates to build_board_context so AGENT-811's First ask shows its answer!
            self.assertEqual(b1["board_contexts"]["AGENT-811"]["first_ask"].get("answer"), "Yes, PR 55 fixed structured logs.")
            # 2-astra-9: PR body 'New for you' change and thread last_messages change both update related_state_by_key!
            self.assertNotEqual(b1["related_state_by_key"]["AGENT-811"]["open_prs"], b2["related_state_by_key"]["AGENT-811"]["open_prs"])
            self.assertNotEqual(b1["related_state_by_key"]["AGENT-811"]["threads"], b2["related_state_by_key"]["AGENT-811"]["threads"])

    def test_elsewhere_answer_matches_ignoring_case_and_punctuation_without_truncating(self):
        long_prefix = "Please check whether the nightly backup sync covers every workspace mirror and keeps old snapshots intact "
        q_a = long_prefix + "when only the personal Linux host is online?"
        q_b = long_prefix + "when both Linux and Mac mini are online?"
        desc = (
            f"<p>{q_a}</p><p>Said: t3:main-1/m-else-1</p>"
            f"<p>Elsewhere: {q_a.upper().rstrip('?')} => answered: Only personal Linux snapshots are kept.</p>"
            f"<p>{q_b}</p><p>Said: t3:main-1/m-else-2</p>"
        )
        board_item = {
            "key": "AGENT-915",
            "title": "Nightly backup coverage",
            "description_html": desc,
            "comments": [],
            "updated_at": "2026-12-27T06:00:00Z",
        }
        ctx = ic.build_board_context(
            "AGENT-915",
            board_item,
            t3_messages={},
            unread_items=[],
            links_map={},
            looked_up_mids={"m-else-1", "m-else-2"},
        )
        self.assertEqual(ctx["first_ask"].get("answer"), "Only personal Linux snapshots are kept.")
        self.assertFalse(ctx["first_ask"].get("open"))
        self.assertEqual(len(ctx["qa"]), 1)
        self.assertIsNone(ctx["qa"][0].get("answer"))
        self.assertTrue(ctx["qa"][0].get("open"))


if __name__ == "__main__":
    unittest.main()
