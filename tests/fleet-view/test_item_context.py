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
    def __init__(self, items: dict[str, dict], comments: dict[str, list[dict]] | None = None):
        self.items = items
        self.comments = comments or {}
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
                if self.path.endswith("/projects/"):
                    body = {"results": [{"id": "proj-agent", "identifier": "AGENT"}]}
                elif "/projects/proj-agent/issues/?" in self.path:
                    rows = []
                    for k, it in parent.items.items():
                        seq = int(k.split("-")[1])
                        rows.append({
                            "id": it["id"],
                            "sequence_id": seq,
                            "name": it["name"],
                            "updated_at": it["updated_at"],
                            "state": "st-1",
                        })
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
                    "<p>why are we burning allowances too fast</p><p>Said: t3:main-1/m-first</p>"
                    "<p>also why are we still burning the claude and gemini subs so fast</p><p>Said: t3:main-1/m-burn</p>"
                ),
            },
            {
                "m-first": {"created_at": "2026-12-26T01:00:00Z", "text": "why are we burning allowances too fast", "is_owner": True},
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


class FleetViewOwnerContextIntegrationTests(unittest.TestCase):
    def test_fleet_view_prints_context_across_sections_and_uses_plane_cache(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            state_dir = tmp / "state"
            state_dir.mkdir(parents=True)
            coord_dir = tmp / "coord"
            coord_dir.mkdir(parents=True)
            db_path = tmp / "statev2.sqlite"
            con = sf.make_db(db_path)
            sf.add_thread(con, "main-1", "p-hq", "Main", "prov-1", "2026-12-27T06:00:00Z", created_by="user")
            sf.add_thread(con, "lead-725", "p-dot", "Claims check (AGENT-725)", "prov-1", "2026-12-27T06:00:00Z", run_status="running")
            for mid, ts, txt in [
                ("msg-ask-1", "2026-12-26T01:00:00Z", "stop made-up claims from reaching me"),
                ("msg-q-open", "2026-12-27T04:00:00Z", "is the small model tested on full history yet?"),
                ("msg-q-ans", "2026-12-26T18:00:00Z", "why weren't we using the newest decision models?"),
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

            # Fake gh binary returning one open PR linked to AGENT-725
            gh_dir = tmp / "bin"
            gh_dir.mkdir()
            gh_bin = gh_dir / "gh"
            gh_bin.write_text(
                "#!/usr/bin/env python3\nimport json, sys\n"
                "if '--state' in sys.argv:\n"
                "  print(json.dumps([{'number':42,'title':'Second reader','repository':{'name':'dotfiles','nameWithOwner':'cartwmic/dotfiles'},"
                "   'body':'Plane: AGENT-725\\nNew for you: second reader live.','isDraft':False}]))\n"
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

            # Unread results store + sibling links file linking msg-q-ans to AGENT-725
            ur_path = state_dir / "unread-results.json"
            ur_path.write_text(json.dumps({
                "version": 1, "seq": 1, "cursors": {}, "items": [{
                    "id": "m-0001", "subject": "Change workflow", "kind": "answer",
                    "title": "Newest decision models", "request": "Asked why we did not use newest decision models",
                    "result": "Gemini Decision 2 plus Guardian is best value at $1.37 per 1,000.",
                    "links": [], "asked_at": "2026-12-26T18:00:00Z", "asked_message_id": "msg-q-ans",
                    "updated_at": "2026-12-26T18:10:00Z", "recorded_at": "2026-12-26T18:10:00Z",
                    "source_message_id": "asst-ans", "in_backlog": False, "status": "seen",
                    "seen_at": "2026-12-26T19:00:00Z", "seen_version_at": "2026-12-26T18:10:00Z",
                    "seen_message_id": "u-seen", "seen_how": "number", "restored_at": None,
                }]
            }))
            ur_path.with_suffix(".links.json").write_text(json.dumps({
                "version": 1, "items": {"m-0001": {"board_items": ["AGENT-725"], "open_question": False}}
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
                    "PATH": f"{gh_dir}:{os.environ.get('PATH', '')}",
                    "T3CODE_THREAD_ID": "main-1",
                    "FLEET_VIEW_STATE": str(state_dir),
                    "FLEET_VIEW_COORDINATOR_DIR": str(coord_dir),
                    "FLEET_VIEW_T3_DB": str(db_path),
                    "FLEET_VIEW_OPEN_ITEMS": str(open_items_bin),
                    "FLEET_VIEW_STATE_MD": str(state_md),
                    "FLEET_VIEW_NOW": "2026-12-27T06:00:00Z",
                    "FLEET_VIEW_UNREAD_SYNC": "0",
                    "UNREAD_RESULTS_STATE": str(ur_path),
                    "PLANE_BASE_URL": fake_plane.base_url,
                    "PLANE_API_KEY": "test-key",
                }
                # Run 1 (cold cache)
                r1 = subprocess.run([sys.executable, str(FLEET_VIEW), "--no-save-shown"], capture_output=True, text=True, env=env, check=False)
                self.assertEqual(r1.returncode, 0, r1.stderr)
                out1 = r1.stdout
                self.assertIn("Owner context (AGENT-725):", out1)
                self.assertIn("stop made-up claims from reaching me", out1)
                self.assertIn("[OPEN — no answer yet]", out1)
                self.assertIn("Gemini Decision 2 plus Guardian", out1)
                # Open question comes before answered question in card block
                self.assertLess(out1.index("[OPEN — no answer yet]"), out1.index("Gemini Decision 2 plus Guardian"))
                # Freezer card has writer-only none-on-record line
                self.assertIn("Owner context (for writer only — none on record", out1)
                # STATE.md tag [AGENT-725] stripped from display while context attached
                self.assertIn("- Second reader scored 17 of 29 in replay.", out1)
                self.assertNotIn("in replay. [AGENT-725]", out1)
                # Work-items fetched once on cold cache
                wi_calls_1 = [c for c in fake_plane.calls if "/work-items/" in c]
                self.assertEqual(len(wi_calls_1), 1)

                # Run 2 (warm cache, unchanged updated_at -> ZERO /work-items/ calls!)
                fake_plane.calls.clear()
                r2 = subprocess.run([sys.executable, str(FLEET_VIEW), "--no-save-shown"], capture_output=True, text=True, env=env, check=False)
                self.assertEqual(r2.returncode, 0, r2.stderr)
                wi_calls_2 = [c for c in fake_plane.calls if "/work-items/" in c]
                self.assertEqual(len(wi_calls_2), 0)
            finally:
                fake_plane.close()


if __name__ == "__main__":
    unittest.main()
