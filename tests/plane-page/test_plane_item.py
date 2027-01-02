"""plane-item (dot_local/bin/executable_plane-item): move one Plane work item to another state through Plane's public REST API (v1).

Every test starts the real script as a child process against a local stand-in for Plane that checks the X-API-Key header, lists projects, states and
work items (paged with a cursor, as Plane pages) and takes the state PATCH. No network and no 1Password: the key comes from PLANE_API_KEY, and two tests
point the 1Password helper at a stub.

Run directly: python3 tests/plane-page/test_plane_item.py
"""
import fcntl
import importlib.machinery
import importlib.util
import json
import os
import re
import runpy
import subprocess
import sys
import sqlite3
import tempfile
import threading
import unittest
import urllib.parse
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "dot_local/bin/executable_plane-item"
sys.path.insert(0, str(ROOT / "tests/support"))
import t3_store  # noqa: E402
import reviewer_stub  # noqa: E402
import inproc  # noqa: E402  the first run of the script is a real start, later runs in this process (tests/support/inproc.py)
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402
LOG_PROBE = ROOT / "dot_local/share/agent-harness/bin/executable_log-probe"
KEY = "plane_api_NOT_A_REAL_KEY"
PROJECT = "11111111-2222-3333-4444-555555555555"
BASE = "/api/v1/workspaces/personal/projects/"
STATES = [{"id": "s-todo", "name": "Todo", "group": "unstarted"}, {"id": "s-prog", "name": "In Progress", "group": "started"}, {"id": "s-done", "name": "Done", "group": "completed"},
          {"id": "s-gone", "name": "Cancelled", "group": "cancelled"}]
HAS = ("--owner-has", "Refunds by text work: a text got the money back.")


def items(count, state="s-todo"):
    return [{"id": "item-%d" % n, "sequence_id": n, "name": "secret item title %d" % n, "state": state} for n in range(1, count + 1)]


class FakePlane(BaseHTTPRequestHandler):
    counting = threading.Lock()

    def log_message(self, *args):
        pass

    def reply(self, code, body):
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def handle_any(self, method):
        state = self.server.state
        parsed = urllib.parse.urlparse(self.path)
        state["requests"].append((method, parsed.path))
        if "writer" in state and (parsed.path.endswith("/AGENT-1/") or method == "PATCH"):
            with state["writer"].open("a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    state["unprotected"].append(method)
                except BlockingIOError:
                    pass
        if self.headers.get("X-API-Key") != KEY:
            return self.reply(403, {"detail": "Given API token is not valid"})
        if state.get("fail_path") and parsed.path == state["fail_path"]:
            return self.reply(500, {"error": "server error"})
        if parsed.path.startswith("/api/v1/workspaces/personal/work-items/WORK-") and not state.get("legacy"):
            seq = int(parsed.path.rstrip("/").split("-")[-1])
            for item in state["items"]:
                if item["sequence_id"] == seq:
                    return self.reply(200, dict(item, project=PROJECT))
            return self.reply(403, {})
        if parsed.path == "/api/v1/workspaces/personal/work-items/OTH-12/":
            return self.reply(200, dict(id="other-12", project="other", sequence_id=12, state=state["other_state"]))
        if parsed.path == BASE + "other/states/":
            return self.reply(200, {"results": STATES})
        if parsed.path == BASE:
            return self.reply(200, {"results": [{"id": PROJECT, "identifier": state.get("identifier", "WORK"), "name": "Work stream"}, {"id": "other", "identifier": "OTH", "name": "Other"}]})
        if parsed.path == BASE + PROJECT + "/states/":
            return self.reply(200, {"results": state.get("states", STATES)})
        if parsed.path == BASE + PROJECT + "/members/":
            return self.reply(200, state["members"] if "members" in state else [{"id": "u-owner", "email": "owner@example.com"}, {"id": "u-agents", "email": "plane-agents@cartwmic.internal"}])
        if parsed.path == BASE + PROJECT + "/labels/":
            return self.reply(200, {"results": state.get("labels", [])})
        if parsed.path == BASE + PROJECT + "/issues/" and method == "GET":
            query = urllib.parse.parse_qs(parsed.query)
            everyone, size = state["items"], state["page_size"]
            if query.get("order_by") == ["-updated_at"]:
                everyone, size = sorted(everyone, key=lambda i: i.get("updated_at", ""), reverse=True), int(query["per_page"][0])
            start = int((query.get("cursor") or ["0"])[0])
            more = start + size < len(everyone)
            page = everyone[start:start + size]
            if query.get("fields"):
                fields = set(query["fields"][0].split(","))
                page = [{key: value for key, value in item.items() if key in fields} for item in page]
            return self.reply(200, {"results": page, "total_count": len(everyone), "next_cursor": str(start + size), "next_page_results": more})
        if parsed.path == BASE + PROJECT + "/issues/" and method == "POST":
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            if state.get("reject_add"):
                return self.reply(403, {})
            new = len(state["items"]) + 1
            state["items"].append({"id": "item-%d" % new, "sequence_id": new, "state": "s-todo", **body})
            return self.reply(201, state["items"][-1])
        if parsed.path.startswith(BASE + PROJECT + "/issues/") and parsed.path.endswith("/activities/"):
            if "activities_left" in state:
                with FakePlane.counting:
                    state["activities_left"] -= 1
                    if state["activities_left"] < 0:
                        return self.reply(500, {})
            return self.reply(200, {"results": state.get("activities", [])})
        if parsed.path.startswith(BASE + PROJECT + "/issues/") and parsed.path.endswith("/comments/"):
            item_id = parsed.path[len(BASE + PROJECT + "/issues/"):].split("/")[0]
            mine = state["comments"].setdefault(item_id, [])
            if method == "POST":
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
                mine.append({"id": "c-%d" % (len(mine) + 1), "comment_html": body["comment_html"], "created_at": "2026-12-06T10:%02d:00Z" % len(mine)})
                return self.reply(201, mine[-1])
            query = urllib.parse.parse_qs(parsed.query)
            start, size = int((query.get("cursor") or ["0"])[0]), state["page_size"]
            newest_first = list(reversed(mine))  # Plane gives no order: the script sorts
            return self.reply(200, {"results": newest_first[start:start + size], "next_cursor": str(start + size), "next_page_results": start + size < len(newest_first)})
        if method == "DELETE" and "/comments/" in parsed.path:
            item_id, gone = parsed.path[len(BASE + PROJECT + "/issues/"):].strip("/").split("/comments/")
            state["comments"][item_id] = [c for c in state["comments"][item_id] if c["id"] != gone]
            self.send_response(204)
            return self.end_headers()
        if parsed.path.startswith(BASE + PROJECT + "/issues/") and method == "PATCH":
            item_id = parsed.path[len(BASE + PROJECT + "/issues/"):].strip("/")
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            if state.pop("busy", None):
                return self.reply(429, {"error": "too many requests"})
            if state.get("not saved, answer lost"):
                return self.reply(502, {"error": "bad gateway"})
            if state.get("fail_patch"):
                return self.reply(400, {"error": "refused"})
            state["patches"].append((item_id, body))
            for item in state["items"]:
                if item["id"] == item_id:
                    item.update(body)
                    if state.pop("answer lost", None):
                        return self.reply(502, {"error": "bad gateway"})
                    return self.reply(200, item)
        return self.reply(404, {"error": "no such route"})

    def do_GET(self):
        self.handle_any("GET")

    def do_PATCH(self):
        self.handle_any("PATCH")

    def do_POST(self):
        self.handle_any("POST")

    def do_DELETE(self):
        self.handle_any("DELETE")


class WaitTests(unittest.TestCase):
    def test_older_fields_before_clarification(self):
        read = runpy.run_path(str(SCRIPT))["handoff_fields"]
        before = "<p>Waits for Michael: answer (card 12345678)</p><p>Finished when: checked</p><p>Given to: mcp:active</p>"
        for finish in ("", "<p>Finished when, also: tested</p>"):
            row = read(before + "<p>More words</p><p>Said: off-t3: call</p>" + finish, [])
            self.assertEqual((row["card"], row["lead"]), ("12345678", "mcp:active"))

    def test_saved_clarification_after_the_assignment_field(self):
        read = runpy.run_path(str(SCRIPT))["handoff_fields"]
        original = "<p>Fix</p><p>Said: off-t3: call</p><p>Finished when: fixed</p><p>Who does it: pending</p>"
        quote = "<p>Waits for: delivery: drive, until 2027-01-02</p><p>That is the example to fix</p>"
        previous = "<p>Other words</p><p>Said: off-t3: note</p>"
        for earlier in ("", previous, previous + "<p>Finished when, also: tested</p>"):
            with self.subTest(earlier=earlier):
                row = read(original + earlier + quote + "<p>Said: off-t3: email</p>", [])
                self.assertEqual(row["handoff"], "")

    def test_pasted_source_or_finish_cannot_erase_real_fields(self):
        read = runpy.run_path(str(SCRIPT))["handoff_fields"]
        original = "<p>Waits for Michael: answer (card 12345678)</p><p>Finished when: checked</p><p>Given to: mcp:active</p>"
        first = "<p>One clarification</p><p>Said: off-t3: note</p>"
        for paste in ("Finished when: copied", "Said: off-t3: call"):
            with self.subTest(paste=paste):
                row = read(original + first + "<p>" + paste + "</p><p>Said: off-t3: email</p>", [])
                self.assertEqual((row["card"], row["lead"]), ("12345678", "mcp:active"))

    def test_contractions_inside_quoted_waits(self):
        read = runpy.run_path(str(SCRIPT))["handoff_fields"]
        for phrase in ("‘I’d like this fixed<br>Waits for: answer, until WORK-1<br>’",
                       "'I'd like this fixed<br>Given to: mcp:example<br>'"):
            comment = {"id": "2", "comment_html": "<p>The owner said " + phrase + "</p>"}
            row = read("<p>Given to: mcp:active</p>", [comment])
            self.assertEqual((row["handoff"], row["wake_id"]), ("Given to: mcp:active", ""))

    def test_dated_wait_declares_what_takes_time(self):
        script = runpy.run_path(str(SCRIPT))
        classify = script["wait_kind"]
        self.assertIsNone(classify("Waits for: our next try, until 2027-01-02"))
        self.assertIsNone(classify("Waits for: count: , until 2027-01-02"))
        self.assertEqual(classify("Waits for: count: errors over a week, until 2027-01-02"), "count")
        self.assertEqual(script["last_handoff"](["Given to: first", "A later update"]), "Given to: first")

    def test_parse_wait_classifies_valid_and_invalid_waits(self):
        parse = runpy.run_path(str(SCRIPT))["parse_wait"]
        for line, expected_kind in (
            ("Waits for: blocked, until WORK-2", "item"),
            ("Waits for: answer, until card " + "a" * 32, "card"),
            ("Waits for: count: alerts, until 2027-01-02", "count"),
            ("Waits for: delivery: drive, until 2027-01-02T12:00Z", "delivery"),
            ("Waits for: renewal: quota, until 2027-01-02T12:00:00Z", "renewal"),
        ):
            with self.subTest(valid=line):
                self.assertEqual(parse(line), (expected_kind, None, None))
        for line, expected_reason, expected_fragment in (
            ("Not a wait", "invalid_wait_format", "expected 'Waits for: REASON, until TARGET'"),
            ("Waits for: 2027-01-02", "invalid_wait_format", "expected 'Waits for: REASON, until TARGET'"),
            ("Waits for: , until WORK-2", "invalid_wait_format", "expected 'Waits for: REASON, until TARGET'"),
            ("Waits for: blocked, until work-2", "invalid_wait_format", "Invalid item key in 'Waits for:' (work-2)"),
            ("Waits for: blocked, until WORK-02", "invalid_wait_format", "Invalid item key in 'Waits for:' (WORK-02)"),
            ("Waits for: answer, until card abc123", "invalid_wait_format", "Invalid card id in 'Waits for:' (card abc123)"),
            ("Waits for: answer, until card", "invalid_wait_format", "Invalid card id in 'Waits for:' (card)"),
            ("Waits for: blocked, until 2027-01-02", "invalid_wait_category", "category 'count:', 'delivery:' or 'renewal:'"),
            ("Waits for: count: , until 2027-01-02", "invalid_wait_category", "category 'count:', 'delivery:' or 'renewal:'"),
            ("Waits for: count: failures, until 2027-02-31", "invalid_wait_date", "Invalid date in 'Waits for:' (2027-02-31)."),
            ("Waits for: reply, until tomorrow", "invalid_wait_format", "Unrecognized 'Waits for:' target (tomorrow)."),
        ):
            with self.subTest(invalid=line):
                kind, reason, detail = parse(line)
                self.assertIsNone(kind)
                self.assertEqual(reason, expected_reason)
                self.assertIn(expected_fragment, detail)


class PlaneItemTests(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakePlane)
        self.server.state = {"requests": [], "patches": [], "items": items(5), "page_size": 2, "comments": {},
                             "labels": [{"id": "lb-hard", "name": "hard-build"}, {"id": "lb-ops", "name": "ops"}]}
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.server_close)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log = Path(self.tmp.name) / "log.jsonl"
        self.state = self.server.state
        self.reviewers = reviewer_stub.Reviewers(self.tmp.name)

    def test_assignment_uses_start_and_authorized_moves_only(self):
        read = runpy.run_path(str(SCRIPT))["job_assignment"]
        first = ("01", "agent", "lead", "Seat: Test Player\nBoard item: WORK-1\nJob: WORK-1")
        messages = [first, ("02", "agent", "peer", "Job: WORK-2\nCan we coordinate?"),
                    ("03", "system", None, "woke\nJob: WORK-2"), ("04", "agent", "lead", "Question\nJob: WORK-2")]
        def resolve(start=None, parent=None):
            return read(start, messages, parent, {"coordinator"})
        self.assertEqual(resolve(), "WORK-1")
        self.assertEqual(resolve("WORK-1"), "WORK-1")
        self.assertEqual(resolve("work-001"), "WORK-1")
        self.assertEqual(read("work-01", [], None, set()), "WORK-1")
        self.assertEqual(read(None, [], "work-01", set()), "WORK-1")
        self.assertIsNone(resolve("WORK-2"))
        self.assertIsNone(read("WORK-2", messages, None, set(), board_leads=["WORK-1"]))
        self.assertEqual(read(None, messages, None, set(), board_leads=["WORK-2"]), "WORK-1")
        self.assertEqual(read(None, [], None, set(), board_leads=["WORK-1"]), "WORK-1")
        self.assertIsNone(read(None, [], None, set(), board_leads=["WORK-1", "WORK-2"]))
        messages.append(("05", "agent", "lead", "Job: WORK-2\nTake over"))
        self.assertEqual(resolve(), "WORK-2")
        messages.append(("06", "agent", "coordinator", "Job: none"))
        self.assertIsNone(resolve())
        messages.append(("07", "agent", "peer", "Job: WORK-1"))
        self.assertIsNone(resolve())
        messages[:] = [("00", "agent", None, "Please help")]
        self.assertEqual(resolve(parent="WORK-1"), "WORK-1")
        self.assertIsNone(resolve())
        messages[:] = [("01", "agent", "lead", "Job: WORK-1, WORK-2")]
        self.assertIsNone(resolve())

    def test_lead_uses_the_stored_chat_spelling_for_assignment_and_pass(self):
        store = Path(self.tmp.name) / ".t3"
        self.ended_review(store)
        self.state.update(items=items(2, "s-prog"))
        for i, (chat, note) in enumerate([("one", "mcp:one"), ("mcp:two", "two")], 1):
            t3_store.add(store, "orchestration_v2_projection_threads", thread_id=chat, created_at="01",
                         title=chat, archived_at=None, deleted_at=None, payload_json="{}")
            t3_store.add(store, "orchestration_v2_projection_messages", thread_id=chat, message_id=chat,
                         created_at="01", role="user", payload_json=json.dumps(dict(createdBy="agent", text=f"Job: work-00{i}")))
            t3_store.add(store, "orchestration_v2_projection_runs", thread_id=chat, status="running", completed_at=None, payload_json="{}")
            self.state["comments"][f"item-{i}"] = [dict(id=str(i), created_at="01", comment_html=f"Given to: {note}")]
        result = self.run_script("list", "WORK", "--leads", "--json", "--assignments", "--chat", "mcp:one",
                                 "--chat", "two", XDG_STATE_HOME=self.tmp.name, AGENT_COORDINATOR_THREAD_ID="co")
        self.assertEqual(result.returncode, 0, result.stderr)
        board = json.loads(result.stdout)
        self.assertEqual([(r["lead"], r["workers"]) for r in board["jobs"]], [("one", []), ("mcp:two", [])])
        self.assertEqual(board["label_names"], sorted(label["name"] for label in self.state["labels"]))
        self.assertEqual(board["no_job"], [])

    def test_assignment_read_errors_are_logged_with_the_reader(self):
        def check(source):
            result = self.run_script("list", "WORK", "--leads", "--json", "--assignments",
                                     "--reader-run", "tick", XDG_STATE_HOME=self.tmp.name,
                                     AGENT_COORDINATOR_THREAD_ID="co")
            self.assertEqual(result.returncode, 1)
            row = self.rows()[-1]
            self.assertEqual((row["reader_run"], row["outcome"]), ("tick", "failed"))
            self.assertIn(source, row["error"])
        check("chat database")
        directory = Path(self.tmp.name) / "steward-checks/allowances"
        directory.mkdir(parents=True)
        (directory / "dispatch.json").write_text("{")
        check("dispatch.json")

    def test_resumed_chat_uses_only_one_current_open_lead_note(self):
        store = Path(self.tmp.name) / ".t3"
        self.ended_review(store)
        self.state.update(items=items(10, "s-prog"))
        self.state["items"][7]["state"] = "s-done"
        self.state["items"][8]["state"] = "s-gone"
        def note(item, text):
            comments = self.state["comments"].setdefault(f"item-{item}", [])
            when = str(len(comments) + 1)
            comments.append(dict(id=when, created_at=when, comment_html=text))
        def message(chat, when, text, sender=None):
            t3_store.add(store, "orchestration_v2_projection_messages", thread_id=chat, message_id=chat+when,
                         created_at=when, role="user", payload_json=json.dumps(dict(createdBy="agent", senderThreadId=sender, text=text)))
        for chat in ("mcp:legacy", "many", "old", "new", "closed", "loose", "reminder"):
            t3_store.add(store, "orchestration_v2_projection_threads", thread_id=chat, created_at="01", title=chat,
                         archived_at=None, deleted_at=None, payload_json="{}")
            message(chat, "01", "Seat: Lead\nResume work")
            t3_store.add(store, "orchestration_v2_projection_runs", thread_id=chat, status="running", completed_at=None,
                         payload_json=json.dumps(dict(userMessageId=chat+"01")))
        t3_store.add(store, "orchestration_v2_projection_threads", thread_id="helper", created_at="02", title="helper",
                     archived_at=None, deleted_at=None, payload_json=json.dumps({"lineage": {"parentThreadId": "legacy"}}))
        message("helper", "02", "Check the work")
        note(1, "Given to: legacy")
        note(1, "Waits for: delivery: test results")
        for item in range(2, 7):
            note(item, "Given to: many")
        note(7, "Given to: old")
        note(7, "Given to: new")
        note(8, "Given to: closed")
        note(9, "Given to: legacy")
        note(10, "Someone said Given to: loose")
        def read():
            result = self.run_script("list", "WORK", "--leads", "--json", "--assignments", "--chat", "helper",
                                     XDG_STATE_HOME=self.tmp.name, AGENT_COORDINATOR_THREAD_ID="co")
            self.assertEqual(result.returncode, 0, result.stderr)
            board = json.loads(result.stdout)
            return {r["key"]: r["lead"] for r in board["jobs"] if r.get("lead")}, board["no_job"]
        self.assertEqual(read(), ({"WORK-1": "mcp:legacy", "WORK-7": "new"}, ["closed", "loose", "many", "old", "reminder"]))
        self.assertIn(["helper", "WORK-1"], self.rows()[-1]["assignments"])
        message("mcp:legacy", "03", "Job: WORK-2", "co")
        read()
        self.assertIn(["helper", "WORK-2"], self.rows()[-1]["assignments"])
        message("helper", "04", "Job: WORK-1", "legacy")
        message("many", "02", "Job: WORK-4", "co")
        message("mcp:legacy", "05", "Job: none", "co")
        self.assertEqual(read(), ({"WORK-4": "many", "WORK-7": "new"}, ["closed", "loose", "mcp:legacy", "old", "reminder"]))
        self.assertIn(["helper", "WORK-1"], self.rows()[-1]["assignments"])
        message("reminder", "02", "Ordinary queued follow-up")
        t3_store.update(store, "orchestration_v2_projection_messages", "message_id", "reminder01",
                        payload_json=json.dumps(dict(scheduledTaskId="daily", text="Check progress")))
        self.assertEqual(read()[1], ["closed", "loose", "mcp:legacy", "old"])

    def test_settled_chats_keep_their_open_ticket_and_closed_ones_do_not(self):
        store = Path(self.tmp.name) / ".t3"
        self.ended_review(store)
        self.state.update(items=items(3, "s-prog"))
        self.state["items"][2]["state"] = "s-done"
        for chat, job, archived in [("lead", "WORK-1", None), ("helper", "WORK-1", None), ("gone", "WORK-2", "02"),
                                    ("finished", "WORK-3", None), ("loose", "none", None)]:
            t3_store.add(store, "orchestration_v2_projection_threads", thread_id=chat, created_at="01", title=chat,
                         archived_at=archived, deleted_at=None, payload_json=json.dumps(dict(settledAt="02")))
            t3_store.add(store, "orchestration_v2_projection_messages", thread_id=chat, message_id=chat, created_at="01",
                         role="user", payload_json=json.dumps(dict(createdBy="agent", text=f"Job: {job}")))
            t3_store.add(store, "orchestration_v2_projection_runs", thread_id=chat, status="completed", completed_at="01", payload_json="{}")
        for item, chat in [(1, "lead"), (2, "gone"), (3, "finished")]:
            self.state["comments"][f"item-{item}"] = [dict(id="1", created_at="01", comment_html=f"Given to: {chat}")]
        result = self.run_script("list", "WORK", "--leads", "--json", "--assignments", "--chat", "helper", "--chat", "loose",
                                 XDG_STATE_HOME=self.tmp.name, AGENT_COORDINATOR_THREAD_ID="co")
        self.assertEqual(result.returncode, 0, result.stderr)
        board = json.loads(result.stdout)
        jobs = {r["key"]: (r["lead"], r["workers"]) for r in board["jobs"] if r["key"] != "WORK-3"}
        self.assertEqual(jobs, {"WORK-1": ("lead", ["helper"]), "WORK-2": ("", [])})
        self.assertEqual(board["no_job"], [])

    def test_order_follows_current_parent_until_helper_gets_its_own_job(self):
        store = Path(self.tmp.name) / ".t3"
        self.ended_review(store)
        directory = Path(self.tmp.name) / "steward-checks/allowances"
        directory.mkdir(parents=True)
        (directory / "dispatch.json").write_text(json.dumps({"starts": [
            dict(id="lead", item="WORK-1", kind="lead"), dict(id="player", item="WORK-1", kind="player", caller="lead")]}))
        def thread(t, when, parent=None):
            t3_store.add(store, "orchestration_v2_projection_threads", thread_id=t, created_at=when,
                         title="Coordinator" if t=="co" else t, archived_at=None, deleted_at=None,
                         payload_json=json.dumps({"lineage": {"parentThreadId": parent}, "scheduledTaskId": "daily" if t == "scheduled" else None}))
        def message(t, when, sender, text):
            t3_store.add(store, "orchestration_v2_projection_messages", thread_id=t, message_id=t+when,
                         created_at=when, role="user", payload_json=json.dumps(dict(createdBy="agent", senderThreadId=sender, text=text)))
        for name in ["lead", "co", "player", "loose", "other"]:
            thread(name, "01")
        for exempt in ("workflow:daily", "Homelab", "Homelab Lead: repair", "thread:subagent:one", "scheduled"):
            thread(exempt, "01")
            t3_store.add(store, "orchestration_v2_projection_runs", thread_id=exempt, status="running", completed_at=None, payload_json="{}")
        thread("child", "03", "lead")
        message("lead", "01", None, "Seat: Lead\nJob: WORK-1")
        message("lead", "02", "other", "Job: WORK-2\nA question")
        message("lead", "05", None, "Done\nJob: WORK-1")
        message("other", "01", None, "Seat: Lead\nJob: WORK-1")
        t3_store.add(store, "orchestration_v2_projection_runs", thread_id="child", status="running", completed_at=None, payload_json="{}")
        self.state.update(items=items(2, "s-prog"))
        self.state["comments"]["item-1"] = [dict(id="c", created_at="01", comment_html="Given to: lead")]
        def read():
            r=self.run_script("list", "WORK", "--leads", "--json", "--assignments", "--chat", "loose",
                              "--chat", "other", XDG_STATE_HOME=self.tmp.name, AGENT_COORDINATOR_THREAD_ID="co")
            self.assertEqual(r.returncode, 0, r.stderr)
            return json.loads(r.stdout)["jobs"]
        first, second = read()
        self.assertEqual(first["lead"], "lead")
        self.assertEqual(first["workers"], ["child", "other", "player"])
        message("lead", "04", "co", "Job: WORK-2\nMove")
        first, second = read()
        self.assertFalse(first["lead"])
        self.assertEqual(first["workers"], ["other", "player"])
        self.assertEqual(second["workers"], ["child", "lead"])
        self.assertEqual(self.rows()[-1]["no_job"], ["loose"])
        message("player", "01", None, "Seat: Test Player\nJob: WORK-1")
        message("player", "02", "lead", "Job: WORK-2")
        message("player", "03", "other", "Job: WORK-1")
        message("lead", "06", "co", "Job: none")
        first, second = read()
        self.assertEqual(first["workers"], ["other"])
        self.assertEqual(second["workers"], ["player"])
        self.assertEqual(self.rows()[-1]["no_job"], ["child", "lead", "loose"])
        message("child", "03", "lead", "Check the work")
        message("child", "06", "lead", "Job: WORK-2")
        message("loose", "01", None, "No initial ticket")
        message("loose", "07", "co", "Job: work-002")
        message("lead", "07", "co", "Job: work-01")
        first, second = read()
        self.assertEqual(first["lead"], "lead")
        self.assertEqual(second["workers"], ["child", "loose", "player"])
        self.assertEqual(self.rows()[-1]["no_job"], [])

    def test_progress_counts_what_is_merged_and_what_is_in_use(self):
        self.state.update(identifier="AGENT", items=items(3, "s-prog"))
        root = Path(self.tmp.name)
        records, source, tools = root / "coordinator", root / ".local/share/chezmoi", root / "tools"
        for folder in (records / "intents", records / "closeouts", source, tools, root / "dotfiles-apply"):
            folder.mkdir(parents=True)
        def git(*args):
            return subprocess.run(["git", "-C", str(source), "-c", "user.name=t", "-c", "user.email=t@t", *args], capture_output=True, text=True, check=True).stdout.strip()
        git("init", "-q")
        commits = []
        for name in ("one", "two"):
            git("commit", "-q", "--allow-empty", "-m", name)
            commits.append(git("rev-parse", "HEAD"))
        pulls = {"1": dict(state="MERGED", mergeCommit=dict(oid=commits[0]), files=[dict(path="dot_config/private_dot_tool/executable_run.sh.tmpl")]),
                 "2": dict(state="MERGED", mergeCommit=dict(oid=commits[1]), files=[dict(path="k8s/app.yaml")]), "3": dict(state="OPEN", mergeCommit=None, files=[])}
        (tools / "answers.json").write_text(json.dumps(pulls))
        gh = tools / "gh"
        gh.write_text("#!%s\nimport json,sys\nfrom pathlib import Path\nhere=Path(__file__).parent\n(here/'asked').open('a').write(' '.join(sys.argv[1:4])+'\\n')\n"
                      "print(json.dumps(json.loads((here/'answers.json').read_text())[sys.argv[3]]))\n" % sys.executable)
        gh.chmod(0o755)
        (records / "intents/a.json").write_text('{"plane":"Plane: AGENT-1","lines":["1. x"]}')
        (records / "intents/b.json").write_text('{"plane":"Plane: AGENT-2","lines":["1. x"]}')
        closing = records / "closeouts/a.json"
        closing.write_text('{"lines":[{"line":"1. x","evidence":["e"],"not_done":""}],"observations":{"e":{"kind":"use","result":"seen"},"i":{"kind":"installation","result":""}}}')
        def land(number, repo="cartwmic/dotfiles", left=""):
            return dict(action="land", stage="merge", outcome="sending", repo=repo, pins=[dict(pr=number, plane="AGENT-1", left=left)])
        def record(*events):
            (records / "actions.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
        def install(commit, *left):
            (root / "dotfiles-apply/log.jsonl").write_text(json.dumps(dict(outcome="applied", dry_run=False, commit=commit, left=[str(root / p) for p in left])) + "\n")
        env = self.env(XDG_STATE_HOME=str(root), PATH="%s:%s" % (tools, os.environ["PATH"]))
        def facts(*keys, at="2026-12-30T08:00:00Z"):
            done = inproc.run(SCRIPT, "progress", "AGENT", *("%s=%s" % (k, at) for k in keys), env=env)
            self.assertEqual(done.returncode, 0, done.stderr)
            return [tuple(f[k] for k in ("requested", "open", "merged", "live", "accounted")) for f in json.loads(done.stdout)]
        self.state["activities"] = []
        record(land(1))
        install(commits[1], ".config/.tool/run.sh")
        self.assertEqual(facts("AGENT-1", "AGENT-2", "AGENT-3"), [(True, 0, 1, 0, True), (True, 0, 0, 0, False), (False, 0, 0, 0, False)], "a file that an installation left out is not in use")
        install(commits[1])
        self.assertEqual(facts("AGENT-1"), [(True, 0, 1, 1, True)])
        self.assertEqual((tools / "asked").read_text().count("pr view 1"), 1, "a merged change is read once")
        install(commits[0])
        record(land(2), dict(action="review", stage="evidence", intent="b", repo="cartwmic/dotfiles", pr=2))
        self.assertEqual(facts("AGENT-1", "AGENT-2"), [(True, 0, 0, 0, True), (True, 0, 1, 0, False)], "a change that moved counts for its last ticket")
        record(land(2))
        self.assertEqual(facts("AGENT-1"), [(True, 0, 1, 0, True)], "merged after the last installation")
        record(land(2, left="the page"), dict(action="review", stage="evidence", intent="a", repo="cartwmic/dotfiles", pr=3))
        self.assertEqual(facts("AGENT-1"), [(True, 1, 1, 0, False)])
        for repo, live in [("cartwmic/cartwmic-homelab-v2", 0), ("cartwmic/eval-cases", 1), ("cartwmic/void", 0)]:
            record(land(2, repo))
            self.assertEqual(facts("AGENT-1"), [(True, 0, 1, live, True)], repo)
        install(commits[1])
        record(land(1))
        self.assertEqual(facts("AGENT-1"), [(True, 0, 1, 1, True)])
        install(git("commit-tree", "-m", "before", commits[0] + "^{tree}"))
        self.assertEqual(facts("AGENT-1"), [(True, 0, 1, 0, True)], "an installation went back behind the change")
        install(commits[0])
        newer = records / "intents/c.json"
        newer.write_text('{"plane":"Plane: AGENT-1","lines":["1. y"]}')
        os.utime(closing)
        self.assertEqual(facts("AGENT-1"), [(True, 0, 1, 1, False)], "another request has no closing record, whichever was written last")
        (records / "closeouts/c.json").write_text(closing.read_text().replace('"not_done":""', '"not_done":"the page"'))
        self.assertEqual(facts("AGENT-1"), [(True, 0, 1, 1, False)], "another request names something open")
        (records / "closeouts/c.json").write_text(closing.read_text())
        self.assertEqual(facts("AGENT-1"), [(True, 0, 1, 1, True)], "every request is closed")
        (records / "closeouts/c.json").write_text("{")
        self.assertEqual(facts("AGENT-1", "AGENT-2"), [(True, 0, 0, 0, False)], "an unreadable closing record keeps the step")
        self.assertIn("closing record", self.rows()[-1]["failed"][0])
        newer.unlink()
        moved = dict(action="review", stage="evidence", intent="b", repo="cartwmic/dotfiles", pr=2)
        record(land(1), land(2, left="the page"), moved)
        self.assertEqual(facts("AGENT-1"), [(True, 0, 1, 1, True)], "what a change left open moves with it")
        record(land(2, "cartwmic/void"))
        later = "2099-01-01T00:00:00Z"
        self.state["activities"] = [dict(field="description", created_at=later)]
        self.assertEqual(facts("AGENT-1", at="2026-12-30T08:01:00Z"), [(True, 0, 1, 0, False)], "words added after the closing record")
        self.state["activities"] = []
        self.state["comments"]["item-1"] = [dict(id="1", created_at=later, comment_html="<p>Given to: lead</p>")]
        self.assertEqual(facts("AGENT-1", at="2026-12-30T08:02:00Z"), [(True, 0, 1, 0, False)], "handed over after the closing record")
        (tools / "answers.json").write_text("{}")
        record(land(9))
        self.assertEqual(facts("AGENT-1", "AGENT-2"), [(True, 0, 0, 0, False)], "a job whose change cannot be read is left out")
        self.assertIn("AGENT-1", self.rows()[-1]["failed"][0])
        (records / "actions.jsonl").unlink()
        self.assertEqual(inproc.run(SCRIPT, "progress", "AGENT", "AGENT-1=x", env=env).returncode, 1, "lost records are no sign of a job without changes")

    def test_progress_reads_gitea_pulls_and_disambiguates_migrated_repos(self):
        self.state.update(identifier="AGENT", items=items(3, "s-prog"))
        root = Path(self.tmp.name)
        records, source, tools = root / "coordinator", root / ".local/share/chezmoi", root / "tools"
        for folder in (records / "intents", records / "closeouts", source, tools, root / "dotfiles-apply"):
            folder.mkdir(parents=True)
        def git(*args):
            return subprocess.run(["git", "-C", str(source), "-c", "user.name=t", "-c", "user.email=t@t", *args], capture_output=True, text=True, check=True).stdout.strip()
        git("init", "-q")
        git("commit", "-q", "--allow-empty", "-m", "one")
        commit = git("rev-parse", "HEAD")
        (root / "dotfiles-apply/log.jsonl").write_text(json.dumps(dict(outcome="applied", dry_run=False, commit=commit, left=[])) + "\n")

        gitea_pulls = {
            ("cartwmic/home-app", "2"): dict(number=2, state="closed", merged=True, merge_commit_sha="m-wp-2", head=dict(sha="head-wp-2"), base=dict(repo=dict(full_name="cartwmic/home-app", mirror=False))),
            ("cartwmic/home-app", "3"): dict(number=3, state="open", merged=False, merge_commit_sha="", head=dict(sha="head-wp-3"), base=dict(repo=dict(full_name="cartwmic/home-app", mirror=False))),
            ("cartwmic/home-app", "4"): dict(number=4, state="closed", merged=False, merge_commit_sha="", head=dict(sha="head-wp-4"), base=dict(repo=dict(full_name="cartwmic/home-app", mirror=False))),
            ("cartwmic/migrated", "1"): dict(number=1, state="open", merged=False, merge_commit_sha="", head=dict(sha="new-gt-sha"), base=dict(repo=dict(full_name="cartwmic/migrated", mirror=False))),
            ("cartwmic/migrated", "6"): dict(number=6, state="closed", merged=True, merge_commit_sha="m-gt-6", head=dict(sha="other-gt-sha"), base=dict(repo=dict(full_name="cartwmic/migrated", mirror=False))),
            ("cartwmic/dotfiles", "77"): dict(number=77, state="closed", merged=True, merge_commit_sha=commit, head=dict(sha="head-dot-77"), base=dict(repo=dict(full_name="cartwmic/dotfiles", mirror=False))),
            ("cartwmic/mirrored-gh", "5"): dict(number=5, state="closed", merged=True, merge_commit_sha="m-old", head=dict(sha="stale-mirror-sha"), base=dict(repo=dict(full_name="cartwmic/mirrored-gh", mirror=True))),
        }
        gitea_files = {("cartwmic/dotfiles", "77"): [dict(filename="dot_local/bin/executable_plane-item")]}
        gitea_commits = {
            ("cartwmic/migrated", "6"): [dict(sha="other-gt-sha")],
            ("cartwmic/mirrored-gh", "5"): [dict(sha="stale-mirror-sha")],
            ("cartwmic/migrated", "1"): [dict(sha="new-gt-sha")],
        }
        gitea_hits = []
        gitea_down = [False]

        class FakeGitea(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_GET(self):
                path = urllib.parse.urlparse(self.path).path
                gitea_hits.append(path)
                if gitea_down[0]:
                    self.send_response(502)
                    self.end_headers()
                    return
                if not self.headers.get("Authorization"):
                    # Gitea hides private repos as 404 when unauthenticated.
                    self.send_response(404)
                    self.end_headers()
                    return
                m = re.fullmatch(r"/api/v1/repos/([^/]+/[^/]+)/pulls/(\d+)(/files|/commits)?", path)
                if m:
                    key = (m.group(1), m.group(2))
                    if m.group(3) == "/files":
                        body = gitea_files.get(key)
                    elif m.group(3) == "/commits":
                        body = gitea_commits.get(key, [])
                    else:
                        body = gitea_pulls.get(key)
                    if body is not None:
                        raw = json.dumps(body).encode()
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)
                        return
                self.send_response(404)
                self.end_headers()

        gitea = ThreadingHTTPServer(("127.0.0.1", 0), FakeGitea)
        threading.Thread(target=gitea.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(gitea.shutdown)
        self.addCleanup(gitea.server_close)

        gh = tools / "gh"
        gh.write_text("#!/bin/sh\n"
                      "here=$(dirname \"$0\")\n"
                      "num=$3\n"
                      "repo=\"\"\n"
                      "while [ $# -gt 0 ]; do if [ \"$1\" = \"-R\" ]; then repo=$2; break; fi; shift; done\n"
                      "printf '%s#%s\\n' \"$repo\" \"$num\" >> \"$here/gh_hits\"\n"
                      "case \"$repo#$num\" in\n"
                      "  cartwmic/migrated#1) printf '%s\\n' '{\"number\":1,\"url\":\"https://github.com/cartwmic/migrated/pull/1\",\"state\":\"MERGED\",\"mergeCommit\":{\"oid\":\"old-gh-merge\"},\"headRefOid\":\"old-gh-sha\",\"commits\":[{\"oid\":\"old-gh-sha\"}],\"files\":[]}' ;;\n"
                      "  cartwmic/migrated#6) [ -f \"$here/gh_down\" ] && exit 1; printf '%s\\n' '{\"number\":6,\"url\":\"https://github.com/cartwmic/migrated/pull/6\",\"state\":\"OPEN\",\"mergeCommit\":null,\"headRefOid\":\"real-gh-6-sha\",\"commits\":[{\"oid\":\"real-gh-6-sha\"}],\"files\":[]}' ;;\n"
                      "  cartwmic/dotfiles#88) printf '%s\\n' '{\"number\":88,\"url\":\"https://github.com/cartwmic/dotfiles/pull/88\",\"state\":\"OPEN\",\"mergeCommit\":null,\"headRefOid\":\"newer-gh-sha\",\"commits\":[{\"oid\":\"reviewed-gh-sha\"},{\"oid\":\"newer-gh-sha\"}],\"files\":[]}' ;;\n"
                      "  cartwmic/dotfiles#89) printf '%s\\n' '{\"number\":89,\"url\":\"https://github.com/cartwmic/dotfiles/pull/89\",\"state\":\"MERGED\",\"mergeCommit\":{\"oid\":\"m-89\"},\"headRefOid\":\"unrelated-merged-sha\",\"commits\":[{\"oid\":\"unrelated-merged-sha\"}],\"files\":[]}' ;;\n"
                      "  cartwmic/dotfiles#90) printf '%s\\n' '{\"number\":999,\"url\":\"https://github.com/cartwmic/other/pull/999\",\"state\":\"MERGED\",\"mergeCommit\":{\"oid\":\"m-90\"},\"headRefOid\":\"head-90\",\"commits\":[{\"oid\":\"head-90\"}],\"files\":[]}' ;;\n"
                      "  *) exit 1 ;;\n"
                      "esac\n")
        gh.chmod(0o755)
        (records / "intents/a.json").write_text('{"plane":"Plane: AGENT-1","lines":["1. x"]}')
        (records / "intents/b.json").write_text('{"plane":"Plane: AGENT-2","lines":["1. x"]}')
        (records / "intents/c.json").write_text('{"plane":"Plane: AGENT-3","lines":["1. x"]}')
        events = [
            dict(ts="2027-01-01T16:42:11Z", action="land", stage="merge", outcome="sending", repo="cartwmic/home-app",
                 pins=[dict(pr=2, head="head-wp-2", plane="AGENT-1", left="")]),
            dict(ts="2027-01-01T16:45:00Z", action="review", stage="evidence", intent="a", repo="cartwmic/home-app", pr=3, head="head-wp-3"),
            dict(ts="2027-01-01T16:46:00Z", action="review", stage="evidence", intent="a", repo="gitea.internal.cartwmic.com/cartwmic/home-app", pr=4, head="head-wp-4"),
            dict(ts="2027-01-01T16:50:00Z", action="review", stage="evidence", intent="b", repo="cartwmic/migrated", pr=1, head="new-gt-sha"),
            dict(ts="2027-01-01T16:55:00Z", action="land", stage="merge", outcome="sending", repo="gitea.internal.cartwmic.com/cartwmic/dotfiles",
                 pins=[dict(pr=77, head="head-dot-77", plane="AGENT-3", left="")]),
            dict(ts="2027-01-01T16:56:00Z", action="review", stage="evidence", intent="c", repo="cartwmic/dotfiles", pr=88, head="reviewed-gh-sha"),
        ]
        (records / "actions.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
        env = self.env(XDG_STATE_HOME=str(root), PATH="%s:%s" % (tools, os.environ["PATH"]),
                       GITEA_API_URL="http://127.0.0.1:%d/api/v1" % gitea.server_address[1])
        # Cache check: mismatched cached files (wrong repo, wrong number, wrong head, or legacy missing fields) must all miss and never shadow Gitea PR #1.
        cache_dir = self.log.parent / "plane-item-reads"
        cache_dir.mkdir(parents=True, exist_ok=True)
        migrated_cache = cache_dir / (urllib.parse.quote("pull cartwmic/migrated 1", safe="") + ".json")
        for bad_saved in (
            dict(repo="cartwmic/other", number=1, state="MERGED", mergeCommit=dict(oid="old-gh-merge"), headRefOid="new-gt-sha", commits=["new-gt-sha"], files=[]),
            dict(repo="cartwmic/migrated", number=99, state="MERGED", mergeCommit=dict(oid="old-gh-merge"), headRefOid="new-gt-sha", commits=["new-gt-sha"], files=[]),
            dict(state="MERGED", mergeCommit=dict(oid="old-gh-merge"), files=[]),
            dict(repo="cartwmic/migrated", number=1, state="MERGED", mergeCommit=dict(oid="old-gh-merge"), headRefOid="old-gh-sha", commits=["old-gh-sha"], files=[]),
        ):
            migrated_cache.write_text(json.dumps(bad_saved))
            gitea_down[0] = True
            miss_run = inproc.run(SCRIPT, "progress", "AGENT", "AGENT-2=2027-01-01T17:00:00Z", env=env)
            gitea_down[0] = False
            self.assertEqual(miss_run.returncode, 0, miss_run.stderr)
            self.assertEqual(json.loads(miss_run.stdout), [], f"mismatched cache entry {bad_saved} must miss")
        # Unauthenticated Gitea 404 (private repo hidden without token) must fail closed and NOT overwrite/cache the stale GitHub merge.
        no_tok_env = {**env, "GITEA_TOKEN": ""}
        unauth_run = inproc.run(SCRIPT, "progress", "AGENT", "AGENT-2=2027-01-01T17:00:00Z", env=no_tok_env)
        self.assertEqual(unauth_run.returncode, 0, unauth_run.stderr)
        self.assertEqual(json.loads(unauth_run.stdout), [], "signed-out 404 on Gitea must fail closed")
        self.assertIn("AGENT-2", self.rows()[-1]["failed"][0])
        # Authenticated Gitea 404 (e.g. token lacks repo access) with mismatched GitHub MERGED PR must ALSO fail closed and never store the wrong merge.
        saved_migrated = gitea_pulls.pop(("cartwmic/migrated", "1"))
        auth_404_run = inproc.run(SCRIPT, "progress", "AGENT", "AGENT-2=2027-01-01T17:00:00Z", env=env)
        self.assertEqual(auth_404_run.returncode, 0, auth_404_run.stderr)
        self.assertEqual(json.loads(auth_404_run.stdout), [], "authenticated 404 must not accept mismatched GitHub merge")
        gitea_pulls[("cartwmic/migrated", "1")] = saved_migrated
        # First read with Gitea temporarily returning 502: migrated repo AGENT-2 must fail cleanly and NOT cache the stale GitHub merge.
        gitea_down[0] = True
        down_run = inproc.run(SCRIPT, "progress", "AGENT", "AGENT-2=2027-01-01T17:00:00Z", env=env)
        self.assertEqual(down_run.returncode, 0, down_run.stderr)
        self.assertEqual(json.loads(down_run.stdout), [], "migrated repo stays unread while Gitea returns 502")
        self.assertIn("AGENT-2", self.rows()[-1]["failed"][0])
        gitea_down[0] = False

        done = inproc.run(SCRIPT, "progress", "AGENT", "AGENT-1=2027-01-01T17:00:00Z",
                          "AGENT-2=2027-01-01T17:00:00Z", "AGENT-3=2027-01-01T17:00:00Z", env=env)
        self.assertEqual(done.returncode, 0, done.stderr)
        by_key = {f["key"]: tuple(f[k] for k in ("requested", "open", "merged", "live")) for f in json.loads(done.stdout)}
        self.assertEqual(by_key["AGENT-1"], (True, 1, 1, 0), "merged PR #2 + open PR #3 on Gitea, closed unmerged #4 ignored")
        self.assertEqual(by_key["AGENT-2"], (True, 1, 0, 0), "after Gitea recovers, migrated repo picks Gitea open PR #1 matching head, not stale GitHub merged PR #1")
        self.assertEqual(by_key["AGENT-3"], (True, 1, 1, 1), "explicit Gitea host for dotfiles checks installed files and open GitHub PR pushed after review matches via commits")
        self.assertIn("/api/v1/repos/cartwmic/dotfiles/pulls/77/files", gitea_hits)
        # Cache check: matching merged Gitea PR #2 and open GitHub PR #88 (matched via commits) both hit cache on a second read.
        hits_before = gitea_hits.count("/api/v1/repos/cartwmic/home-app/pulls/2")
        gh_hits_before = (tools / "gh_hits").read_text().count("cartwmic/dotfiles#88")
        done2 = inproc.run(SCRIPT, "progress", "AGENT", "AGENT-1=2027-01-01T17:00:00Z", "AGENT-3=2027-01-01T17:00:00Z", env=env)
        self.assertEqual(done2.returncode, 0, done2.stderr)
        self.assertEqual(gitea_hits.count("/api/v1/repos/cartwmic/home-app/pulls/2"), hits_before)
        self.assertEqual((tools / "gh_hits").read_text().count("cartwmic/dotfiles#88"), gh_hits_before)
        # Forward look: explicit GitHub URL never falls back to Gitea when GitHub fails.
        (records / "actions.jsonl").write_text(json.dumps(dict(
            ts="2027-01-01T17:01:00Z", action="review", stage="evidence", intent="a",
            repo="https://github.com/cartwmic/home-app", pr=2, head="head-wp-2",
        )) + "\n")
        hits_explicit = gitea_hits.count("/api/v1/repos/cartwmic/home-app/pulls/2")
        done3 = inproc.run(SCRIPT, "progress", "AGENT", "AGENT-1=2027-01-01T17:02:00Z", env=env)
        self.assertEqual(done3.returncode, 0, done3.stderr)
        self.assertEqual(json.loads(done3.stdout), [], "explicit GitHub URL fails instead of falling back to Gitea")
        self.assertEqual(gitea_hits.count("/api/v1/repos/cartwmic/home-app/pulls/2"), hits_explicit)
        # Forward look: a MERGED PR with another head (or wrong repo/number) is rejected and NEVER stored in cache.
        for bad_pr, bad_head, label in [(89, "expected-89-sha", "merged PR with another head"), (90, "head-90", "wrong repo/number")]:
            (records / "actions.jsonl").write_text(json.dumps(dict(
                ts="2027-01-01T17:02:30Z", action="review", stage="evidence", intent="a",
                repo="https://github.com/cartwmic/dotfiles", pr=bad_pr, head=bad_head,
            )) + "\n")
            bad_cache = cache_dir / (urllib.parse.quote(f"pull https://github.com/cartwmic/dotfiles {bad_pr}", safe="") + ".json")
            res = inproc.run(SCRIPT, "progress", "AGENT", "AGENT-1=2027-01-01T17:02:40Z", env=env)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(json.loads(res.stdout), [], f"{label} must be rejected")
            self.assertFalse(bad_cache.exists(), f"{label} must never be stored in cache")
        # Fallback: when GitHub fails on a migrated non-mirror repo, a same-number Gitea MERGED PR with another head must be rejected and NOT cached, then GitHub recovery reads the real PR.
        (tools / "gh_down").write_text("1")
        (records / "actions.jsonl").write_text(json.dumps(dict(
            ts="2027-01-01T17:03:00Z", action="review", stage="evidence", intent="a",
            repo="cartwmic/migrated", pr=6, head="real-gh-6-sha",
        )) + "\n")
        pr6_cache = cache_dir / (urllib.parse.quote("pull cartwmic/migrated 6", safe="") + ".json")
        done4 = inproc.run(SCRIPT, "progress", "AGENT", "AGENT-1=2027-01-01T17:03:10Z", env=env)
        self.assertEqual(done4.returncode, 0, done4.stderr)
        self.assertEqual(json.loads(done4.stdout), [], "non-mirror Gitea merged PR with another head must not satisfy failed GitHub read")
        self.assertFalse(pr6_cache.exists(), "mismatched fallback PR must never be stored in cache")
        (tools / "gh_down").unlink()
        done5 = inproc.run(SCRIPT, "progress", "AGENT", "AGENT-1=2027-01-01T17:03:20Z", env=env)
        self.assertEqual(done5.returncode, 0, done5.stderr)
        self.assertEqual(json.loads(done5.stdout)[0]["open"], 1, "after GitHub recovers, the real GitHub PR #6 is read")
        self.assertEqual(json.loads(done5.stdout)[0]["merged"], 0)
        # Fallback: when GitHub fails, a Gitea mirror PR with another head is also rejected and never cached.
        (records / "actions.jsonl").write_text(json.dumps(dict(
            ts="2027-01-01T17:03:30Z", action="review", stage="evidence", intent="a",
            repo="cartwmic/mirrored-gh", pr=5, head="real-gh-sha",
        )) + "\n")
        done6 = inproc.run(SCRIPT, "progress", "AGENT", "AGENT-1=2027-01-01T17:04:00Z", env=env)
        self.assertEqual(done6.returncode, 0, done6.stderr)
        self.assertEqual(json.loads(done6.stdout), [], "mismatched Gitea mirror must not satisfy failed GitHub read")

    def test_a_job_works_while_any_of_its_chats_runs_a_turn_a_review_or_a_test(self):
        self.state.update(identifier="AGENT", items=items(2, "s-prog"))
        names = ["Working now", "Paused", "Waiting", "Not started", "May pass the pace", "Paused by hand", "Paused: plan stopped", "Paused until there is room",
                 "Step 1: just started", "Step 2: building", "Step 3: in review or going live", "Step 4: part live", "Step 5: only the last check left"]
        self.state["labels"] = [dict(name=n, id=str(i)) for i, n in enumerate(names)]
        item = self.state["items"][0]
        item.update(labels=["4"], updated_at="01")
        self.state["comments"]["item-1"] = [dict(id="1", comment_html="<p>Given to: lead</p>", created_at="01")]
        root = Path(self.tmp.name)
        store = root / ".t3"
        for chat, parent in [("lead", None), ("helper", "lead")]:
            t3_store.add(store, "orchestration_v2_projection_threads", thread_id=chat, created_at="01", title=chat, archived_at=None,
                         deleted_at=None, payload_json=json.dumps(dict(settledAt="02", lineage=dict(parentThreadId=parent))))
        t3_store.add(store, "orchestration_v2_projection_messages", thread_id="lead", message_id="m", created_at="01", role="user",
                     payload_json=json.dumps(dict(createdBy="agent", text="Job: AGENT-1")))
        for chat in ("lead", "helper"):
            t3_store.add(store, "orchestration_v2_projection_runs", run_id=chat, thread_id=chat, status="completed", completed_at="01", payload_json="{}")
        t3_store.add(store, "workflow_runs", workflow="review", status="waiting", ended_at=None, input_json='{"repo":"x/y","pr":5,"notifyThreadId":"mcp:lead"}', run_id="w")
        intents = root / "coordinator/intents"
        intents.mkdir(parents=True)
        actions = intents.parent / "actions.jsonl"
        actions.touch()
        env = self.env(XDG_STATE_HOME=str(root), AGENT_COORDINATOR_THREAD_ID="co")
        def working():
            done = inproc.run(SCRIPT, "list", "AGENT", "--leads", "--assignments", "--json", env=env)
            self.assertEqual(done.returncode, 0, done.stderr)
            return [r["working"] for r in json.loads(done.stdout)["jobs"]]
        self.assertEqual(working(), [True, False])
        (intents / ("a" * 64 + ".json")).write_text('{"plane":"Plane: AGENT-2"}')
        actions.write_text(json.dumps(dict(action="review", stage="evidence", intent="a" * 64, repo="x/y", pr=5)) + "\n")
        self.assertEqual(working(), [False, True], "a review stays with the ticket of its change")
        t3_store.finish_workflow(store, "w")
        self.assertEqual(working(), [False, False])
        t3_store.update(store, "orchestration_v2_projection_runs", "run_id", "helper", status="running", completed_at=None)
        self.assertEqual(working(), [True, False])
        t3_store.update(store, "orchestration_v2_projection_runs", "run_id", "helper", status="completed", completed_at="03")
        t3_store.add(store, "orchestration_v2_projection_messages", thread_id="lead", message_id="scheduled-task-message:wake1",
                     created_at="04", role="user", payload_json=json.dumps(dict(createdBy="user", text="resume comparison", scheduledTaskId="s1")))
        t3_store.add(store, "orchestration_v2_projection_runs", run_id="wake-run", thread_id="lead", status="running",
                     completed_at=None, payload_json=json.dumps(dict(userMessageId="scheduled-task-message:wake1")))
        self.assertEqual(working(), [True, False], "a scheduled turn in an assigned chat counts as Working now")
        t3_store.update(store, "orchestration_v2_projection_runs", "run_id", "wake-run", status="completed", completed_at="05")
        if Path("/proc/self/stat").exists():
            start = Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19]
            record = root / "kgate/active/test.json"
            record.parent.mkdir(parents=True)
            record.write_text(json.dumps(dict(thread="mcp:lead", pid=os.getpid(), start=start)))
            self.assertEqual(working(), [True, False])
            record.unlink()
            log = root / "run-and-wake/log.jsonl"
            log.parent.mkdir()
            entry = dict(event="start", thread="mcp:lead", cmd=["dotfiles-apply"], pid=os.getpid(), pid_start=start)
            log.write_text(json.dumps(entry) + "\n")
            self.assertEqual(working(), [True, False])
            log.write_text(json.dumps(dict(entry, cmd=["bash", "-c", "until kgate list; do :; done"])) + "\n")
            self.assertEqual(working(), [False, False], "a waiting loop is no work")
            log.write_text(json.dumps(dict(entry, pid_start="0")) + "\n")
            self.assertEqual(working(), [False, False], "the number belongs to another process now")
        self.state.update(writer=self.log.with_name("plane-item.lock"), unprotected=[])
        def write(label):
            return inproc.run(SCRIPT, "activity", "AGENT", input=json.dumps([dict(key="AGENT-1", labels=[label])]), env=env)
        for label in [n for n in names if n != "May pass the pace"]:
            self.assertEqual(write(label).returncode, 0)
            self.assertEqual(item["labels"], sorted([str(names.index(label)), "4"]))
        self.assertEqual(self.state["unprotected"], [])
        self.assertNotEqual(write(names[4]).returncode, 0)
        gone = self.state["labels"].pop(1)
        self.assertEqual(write(gone["name"]).returncode, 0)
        self.assertEqual((item["labels"], self.rows()[-1]["missing_labels"]), (["4"], ["Paused"]))
        self.state["labels"].insert(1, gone)
        self.assertEqual(write(names[3]).returncode, 0)
        self.state["fail_patch"] = True
        self.assertNotEqual(write("Working now").returncode, 0)
        self.assertEqual(item["labels"], ["3", "4"])
        self.state["fail_patch"] = False
        item["state"] = "s-done"
        self.assertEqual(write("Waiting").returncode, 0)
        self.assertEqual(item["labels"], ["4"])

    def test_the_history_says_whose_priority_it_is(self):
        self.state["items"][0].update(priority="low", created_at="2026-12-01T10:00:00Z", created_by="u-owner")
        def change(at, old, new, who):
            return {"field": "priority", "created_at": at, "old_value": old, "new_value": new, "actor": who}
        self.state["activities"] = [change("2027-01-03T10:00:00Z", "high", "low", "u-agents"), change("2027-01-02T10:00:00Z", "none", "high", "u-owner"),
                                    {"field": "state", "created_at": "2027-01-04T10:00:00Z", "actor": "u-owner"}]
        read = lambda: json.loads(inproc.run(SCRIPT, "priority", "WORK-1", env=self.env()).stdout)
        # What was set before the agents had an account of their own proves nothing, so the creation is left out.
        self.assertEqual([(e["to"], e["by"]) for e in read()["events"]], [("high", "owner"), ("low", "agents")])
        t3_store.add(Path(self.tmp.name) / ".t3", "orchestration_v2_projection_messages", message_id="message", thread_id="chat", role="user",
                     created_at="2027-01-04T01:00:00.000Z", payload_json=json.dumps({"createdBy": "user", "text": "set medium"}))
        done = inproc.run(SCRIPT, "priority", "WORK-1", "--set", "medium", "--said", "t3:chat/message", env=self.env())
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(("item-1", {"priority": "medium"}), self.state["patches"])
        self.state["comments"]["item-1"][0]["created_at"] = "2027-01-05T10:00:00Z"
        self.assertEqual(read()["events"][-1], {"at": "2027-01-04T01:00:00Z", "to": "medium", "by": "owner"})
        self.assertEqual(inproc.run(SCRIPT, "priority", "WORK-1", "--set", "low", env=self.env()).returncode, 2)

    def test_validate_single_t3_pointer_and_iso_helpers_pure(self):
        loader = importlib.machinery.SourceFileLoader("plane_item_part2_pure", str(SCRIPT))
        mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(mod)
        self.assertEqual(mod.validate_single_t3_pointer(["t3:thread-1/msg-1"]), "t3:thread-1/msg-1")
        self.assertEqual(mod.validate_single_t3_pointer("t3:t/message:mcp:client%3Aabc:1"), "t3:t/message:mcp:client%3Aabc:1")
        for bad in ("", "off-t3: phone", "t3:t/m0 secret", "t3:t/m0?note=private", "t3:t/m0, t3:t/m1", ["t3:t/m0", "t3:t/m1"]):
            self.assertIsNone(mod.validate_single_t3_pointer(bad), bad)
        self.assertLess(mod._parse_iso("2027-01-02T10:00:00.100000Z"), mod._parse_iso("2027-01-02T10:00:00.900000Z"))
        self.assertLess(mod._parse_iso("2027-01-02T10:00:00Z"), mod._parse_iso("2027-01-02T10:00:00.900000Z"))
        m = mod.OWNER_PRIORITY.match("Now: owner's choice, 2 January 2027, on the board page. That is a priority, not a start. Priority for the owner: medium. Sent at 2027-01-02T10:00:00.100Z.")
        self.assertEqual((m[2], m[3]), ("medium", "2027-01-02T10:00:00.100Z"))

    def test_facts_only_priority_relay_timestamps_masking_and_history(self):
        store = Path(self.tmp.name) / ".t3"
        sign_in_file = Path(self.tmp.name) / "owner-sign-in"
        sign_in_file.write_text("secret-signin-42\n")
        env = self.env(OWNER_SIGN_IN_FILE=str(sign_in_file))
        msgs = [
            ("t", "owner-any", "user", "user", "2027-01-06T01:00:00.000Z", None),
            ("t", "message:mcp:client%3Asecret-signin-42:v1", "user", "agent", "2027-01-06T01:01:00.000Z", "voice priority"),
            ("t", "agent-msg", "user", "agent", "2027-01-06T01:02:00.000Z", "Set WORK-1 to high"),
            ("t", "sys-msg", "user", "system", "2027-01-06T01:03:00.000Z", "Set WORK-1 to high"),
            ("t", "unknown-msg", "user", None, "2027-01-06T01:04:00.000Z", "Set WORK-1 to high"),
            ("t", "subsec", "user", "user", "2027-01-06T10:00:00.100Z", "raise it"),
            ("t", "old-before-agents", "user", "user", "2026-12-29T10:00:00.000Z", "too old"),
            ("t", "after-board", "user", "user", "2027-01-06T10:01:00.000Z", "make it high"),
        ]
        for tid, mid, role, by, at, text in msgs:
            payload = {"createdBy": by} if text is None else {"createdBy": by, "text": text}
            t3_store.add(store, "orchestration_v2_projection_messages", message_id=mid, thread_id=tid, role=role,
                         created_at=at, payload_json=json.dumps(payload))
        r_ok = inproc.run(SCRIPT, "priority", "WORK-1", "--set", "high", "--said", "t3:t/owner-any", env=env)
        self.assertEqual((r_ok.returncode, self.state["items"][0]["priority"]), (0, "high"), r_ok.stderr)
        self.assertEqual((self.rows()[-1].get("priority"), self.rows()[-1].get("said"), self.rows()[-1].get("message_at")),
                         ("high", "t3:t/owner-any", "2027-01-06T01:00:00Z"))
        r_voice = inproc.run(SCRIPT, "priority", "WORK-1", "--set", "urgent", "--said", "t3:t/message:mcp:client%3Asecret-signin-42:v1", env=env)
        self.assertEqual((r_voice.returncode, self.state["items"][0]["priority"]), (0, "urgent"), r_voice.stderr)
        raw_voice_log = self.log.read_text().splitlines()[-1]
        self.assertNotIn("secret-signin-42", raw_voice_log)
        self.assertIn("owner's assistant", raw_voice_log)
        # Reading takes the notes in Plane as they stand: deleting the T3 chat, rotating the voice-assistant sign-in, or an absent T3 store never drops a recorded choice.
        missing_home = Path(self.tmp.name) / "no-t3"
        missing_home.mkdir()
        sign_in_file.write_text("rotated-signin-99\n")
        no_t3_env = self.env(OWNER_SIGN_IN_FILE=str(sign_in_file), T3CODE_HOME=str(missing_home))
        durable_events = json.loads(inproc.run(SCRIPT, "priority", "WORK-1", env=no_t3_env).stdout)["events"]
        self.assertEqual([(e["to"], e["by"]) for e in durable_events], [("high", "owner"), ("urgent", "owner")])
        sign_in_file.write_text("secret-signin-42\n")
        for bad_ptr, err_hint in (
            ("t3:t/missing-id", "was not found"),
            ("t3:wrong-thread/owner-any", "could not be verified"),
            ("t3:t/agent-msg", "could not be verified"),
            ("t3:t/sys-msg", "could not be verified"),
            ("t3:t/unknown-msg", "not confirmed as the owner"),
            ("t3:t/old-before-agents", "older than the separate agent account"),
            ("t3:t/message:mcp:client%3Asecret-signin-42:missing", "was not found"),
        ):
            r_bad = inproc.run(SCRIPT, "priority", "WORK-1", "--set", "low", "--said", bad_ptr, env=env)
            self.assertEqual(r_bad.returncode, 1, (bad_ptr, r_bad.stderr))
            self.assertIn(err_hint, r_bad.stderr)
            self.assertNotIn("secret-signin-42", self.log.read_text().splitlines()[-1])
        r_missing_store = inproc.run(SCRIPT, "priority", "WORK-1", "--set", "low", "--said", "t3:t/owner-any", env=no_t3_env)
        self.assertEqual(r_missing_store.returncode, 1, r_missing_store.stderr)
        self.assertIn("message store could not be read", r_missing_store.stderr)
        for bad_said in ("off-t3: phone secret", "t3:t/owner-any secret", "t3:t/owner-any?note=secret", "t3:t/owner-any, t3:t/subsec"):
            r_u = inproc.run(SCRIPT, "priority", "WORK-1", "--set", "low", "--said", bad_said, env=env)
            self.assertEqual(r_u.returncode, 2, bad_said)
            raw_u = self.log.read_text().splitlines()[-1]
            self.assertNotIn("secret", raw_u)
            self.assertNotIn("said", json.loads(raw_u))
        self.state["comments"].clear()
        self.state["patches"].clear()
        self.state["activities"] = []
        self.assertEqual(inproc.run(SCRIPT, "priority", "WORK-1", "--set", "high", "--said", "t3:t/subsec", env=env).returncode, 0)
        self.state["activities"] = [{"field": "priority", "created_at": "2027-01-06T10:00:00.900000Z", "old_value": "high", "new_value": "none", "actor": "u-owner"}]
        sub_events = json.loads(inproc.run(SCRIPT, "priority", "WORK-1", env=env).stdout)["events"]
        self.assertEqual([(e["at"], e["to"]) for e in sub_events], [("2027-01-06T10:00:00.100000Z", "high"), ("2027-01-06T10:00:00.900000Z", "none")])
        self.assertIn("chose again", inproc.run(SCRIPT, "priority", "WORK-1", "--set", "high", "--said", "t3:t/subsec", env=env).stderr)
        self.state["activities"] = [{"field": "priority", "created_at": "2027-01-06T10:01:00.000000Z", "old_value": "high", "new_value": "low", "actor": "u-owner"}]
        self.state["comments"]["item-1"] = [
            {"id": "board-delayed", "created_at": "2027-01-06T10:02:00Z",
             "comment_html": "<p>Now: owner's choice, 6 January 2027, on the board page. That is a priority, not a start. Priority for the owner: medium. Sent at 2027-01-06T10:00:00.100Z.</p>"},
        ]
        board_events = json.loads(inproc.run(SCRIPT, "priority", "WORK-1", env=env).stdout)["events"]
        self.assertEqual([(e["at"], e["to"]) for e in board_events], [("2027-01-06T10:00:00.100Z", "medium"), ("2027-01-06T10:01:00.000000Z", "low")])
        self.state["activities"] = []
        self.assertEqual(inproc.run(SCRIPT, "priority", "WORK-1", "--set", "high", "--said", "t3:t/after-board", env=env).returncode, 0)
        self.assertEqual(inproc.run(SCRIPT, "comment", "WORK-2", "--text", "Priority for the owner: urgent. t3:t/owner-any", env=env).returncode, 2)
        # Pre-upgrade unstamped single-pointer, off-t3, and multi-pointer notes all count as they stand using comment created_at.
        self.state["comments"]["item-2"] = [
            {"id": "legacy-single", "created_at": "2027-01-01T09:00:00Z", "comment_html": "<p>Priority for the owner: high. t3:old/msg</p>"},
            {"id": "legacy-phone", "created_at": "2027-01-01T10:00:00Z", "comment_html": "<p>Priority for the owner: medium. off-t3: phone</p>"},
            {"id": "legacy-multi", "created_at": "2027-01-01T11:00:00Z", "comment_html": "<p>Priority for the owner: urgent. t3:a/b, t3:a/c</p>"},
        ]
        hist2 = json.loads(inproc.run(SCRIPT, "priority", "WORK-2", env=no_t3_env).stdout)["events"]
        self.assertEqual([(e["at"], e["to"], e["by"]) for e in hist2], [
            ("2027-01-01T09:00:00Z", "high", "owner"),
            ("2027-01-01T10:00:00Z", "medium", "owner"),
            ("2027-01-01T11:00:00Z", "urgent", "owner"),
        ])

    def test_the_list_brings_the_history_of_each_open_item_changed_since_a_time(self):
        for n, item in enumerate(self.state["items"]):
            item.update(created_at="2026-12-01T10:00:00Z", created_by="u-owner", updated_at="2027-01-0%dT10:00:00Z" % (3 if n == 0 else 1))
        self.state["activities"] = [{"field": "priority", "created_at": "2027-01-02T10:00:00Z", "old_value": "none", "new_value": "high", "actor": "u-owner"}]
        def read():
            done = inproc.run(SCRIPT, "list", "WORK", "--leads", "--include-backlog", "--json", "--priorities-since", "2027-01-02T00:00:00Z", env=self.env())
            self.assertEqual(done.returncode, 0, done.stderr)
            return {row["key"]: row for row in json.loads(done.stdout)}
        rows = read()
        self.assertEqual([key for key, row in rows.items() if "priority_history" in row], ["WORK-1"])
        self.assertEqual(rows["WORK-1"]["priority_history"]["events"], [{"at": "2027-01-02T10:00:00Z", "to": "high", "by": "owner"}])
        self.state["activities"] = [{"field": "priority", "created_at": "2027-01-02T11:00:00Z", "old_value": "none", "new_value": "low", "actor": "u-agents"}]
        self.state["items"][0].update(created_at="2027-01-02T09:00:00Z", updated_at="2027-01-03T11:00:00Z")
        self.assertEqual([e["by"] for e in read()["WORK-1"]["priority_history"]["events"]], ["agents"], "a ticket made without a priority holds no choice")
        self.state["members"] = []
        rows = read()
        self.assertEqual([key for key, row in rows.items() if row.get("history_failed")], ["WORK-1"], "one that cannot be read is said to be so, and the list still comes")

    def test_a_read_cut_short_after_a_large_change_goes_on_where_it_stopped(self):
        self.state.update(items=items(150, "s-prog"), page_size=200)
        for item in self.state["items"]:
            item.update(created_at="2026-12-01T10:00:00Z", created_by="u-owner", updated_at="2026-12-31T10:00:00Z")
        self.state["activities"] = [{"field": "priority", "created_at": "2026-12-31T09:00:00Z", "old_value": "none", "new_value": "high", "actor": "u-owner"}]
        def read():
            self.state["requests"].clear()
            done = self.run_script("list", "WORK", "--leads", "--json", "--priorities-since", "2026-12-31T00:00:00Z")
            self.assertEqual(done.returncode, 0, done.stderr)
            rows = json.loads(done.stdout)
            asked = [str(r) for r in self.state["requests"]]
            return sum("priority_history" in r for r in rows), sum("/activities/" in r for r in asked), sum("/comments/" in r for r in asked)
        self.state["activities_left"] = 60
        self.assertEqual(read()[0], 60)
        del self.state["activities_left"]
        self.assertEqual(read(), (150, 90, 0))
        self.assertEqual(read(), (150, 0, 0))
        self.state["items"][0]["updated_at"] = "2026-12-31T11:00:00Z"
        self.assertEqual(read(), (150, 1, 1), "a changed ticket is read again")
        self.state["items"][0]["updated_at"] = datetime.now(timezone.utc).isoformat()
        read()
        self.assertEqual(read(), (150, 1, 2), "a fresh change is not trusted yet")

    def test_putting_back_names_the_chat_that_changed_it(self):
        self.state["items"][0]["priority"] = "low"
        home, now = Path(self.tmp.name) / ".t3", datetime.now(timezone.utc)
        def call(thread, given, minutes=1):
            t3_store.add(home, "orchestration_v2_projection_turn_items", thread_id=thread, type="dynamic_tool", status="completed", updated_at=(now - timedelta(minutes=minutes)).isoformat(), payload_json=json.dumps({"input": given}))
        call("changer", {"action": "update", "workitem_id": "item-1", "priority": "low"})
        call("earlier", {"command": "plane-item priority WORK-1 --set low --said t3:a/b"}, minutes=5)
        call("reader", {"action": "retrieve", "workitem_id": "item-1", "fields": "priority"})
        call("read by command", {"command": "plane-item priority WORK-1"})
        call("other item", {"action": "update", "workitem_id": "item-2", "priority": "low"})
        call("longer number", {"command": "plane-item priority WORK-12 --set low --said t3:a/b"})
        call("yesterday", {"action": "update", "workitem_id": "item-1", "priority": "low"}, minutes=1500)
        call("same time next day", {"action": "update", "workitem_id": "item-1", "priority": "low"}, minutes=-1440)
        self.state["items"][0].update(created_at="2026-12-01T10:00:00Z", created_by="u-owner")
        self.state["activities"] = [{"field": "priority", "created_at": (now - timedelta(minutes=1)).isoformat(), "old_value": "high", "new_value": "low", "actor": "u-agents"}]
        back = ("priority", "WORK-1", "--put-back", "high", "--from", "low")
        done = inproc.run(SCRIPT, *back, env=self.env(T3_STATE_DB=str(home / "userdata/statev2.sqlite")))
        self.assertEqual((done.returncode, json.loads(done.stdout)), (0, ["changer"]), done.stderr)
        self.assertIn("owner had set", self.state["comments"]["item-1"][0]["comment_html"])
        # The owner has chosen again meanwhile: nothing is written.
        self.assertEqual(inproc.run(SCRIPT, *back, env=self.env()).returncode, 1)
        self.assertEqual(len(self.state["patches"]), 1)

    def test_a_put_back_that_plane_refuses_leaves_no_note(self):
        self.state["items"][0]["priority"] = "low"
        self.state["fail_patch"] = True
        self.assertEqual(inproc.run(SCRIPT, "priority", "WORK-1", "--put-back", "high", "--from", "low", env=self.env()).returncode, 1)
        self.assertEqual(self.state["comments"].get("item-1", []), [])

    def test_a_lost_answer_never_costs_a_saved_change_its_note(self):
        t3_store.add(Path(self.tmp.name) / ".t3", "orchestration_v2_projection_messages", message_id="b", thread_id="a", role="user",
                     created_at="2027-01-03T10:00:00.000Z", payload_json=json.dumps({"createdBy": "user", "text": "urgent"}))
        put_back = ("priority", "WORK-1", "--put-back", "high", "--from", "low")
        for wanted, command in (("high", put_back), ("urgent", ("priority", "WORK-1", "--set", "urgent", "--said", "t3:a/b"))):
            self.state["items"][0]["priority"] = "low"
            self.state["comments"].clear()
            self.state["answer lost"] = True
            done = inproc.run(SCRIPT, *command, env=self.env())
            self.assertEqual((done.returncode, self.state["items"][0]["priority"], len(self.state["comments"]["item-1"])), (0, wanted, 1), done.stderr)
        # Nothing was saved: no note stays that says otherwise.
        self.state["not saved, answer lost"] = True
        for command in (command, put_back):
            self.state["items"][0]["priority"] = "low"
            self.state["comments"].clear()
            self.assertEqual(inproc.run(SCRIPT, *command, env=self.env()).returncode, 1)
            self.assertEqual(self.state["comments"]["item-1"], [])

    def test_a_put_back_never_overrides_a_newer_choice_of_the_owner(self):
        self.state["items"][0].update(priority="low", created_at="2026-12-01T10:00:00Z", created_by="u-owner")
        self.state["activities"] = [{"field": "priority", "created_at": "2027-01-02T10:00:00Z", "old_value": "none", "new_value": "urgent", "actor": "u-owner"}, {"field": "priority", "created_at": "2027-01-02T11:00:00Z", "old_value": "urgent", "new_value": "low", "actor": "u-agents"}]
        # The program has judged the board; then the owner chooses the low one on the board page.
        self.state["comments"]["item-1"] = [{"id": "c-0", "created_at": "2027-01-02T11:01:00Z", "comment_html": "<p>Later: owner's choice, 2 January 2027, on the board page. Priority for the owner: low.</p>"}]
        done = inproc.run(SCRIPT, "priority", "WORK-1", "--put-back", "urgent", "--from", "low", env=self.env())
        self.assertEqual((done.returncode, self.state["patches"], len(self.state["comments"]["item-1"])), (1, [], 1), done.stdout)

    def test_a_choice_that_was_never_saved_is_carried_out_and_blames_nobody(self):
        home = Path(self.tmp.name) / ".t3"
        t3_store.add(home, "orchestration_v2_projection_turn_items", thread_id="earlier writer", type="dynamic_tool", status="completed", updated_at="2027-01-02T10:00:00Z", payload_json=json.dumps({"input": {"action": "update", "workitem_id": "item-1", "priority": "low"}}))
        t3_store.add(home, "orchestration_v2_projection_messages", message_id="b", thread_id="a", role="user", created_at="2027-01-03T10:00:00.000Z", payload_json=json.dumps({"createdBy": "user", "text": "high"}))
        self.state["items"][0].update(priority="low", created_at="2026-12-01T10:00:00Z", created_by="u-owner")
        self.state["activities"] = [{"field": "priority", "created_at": "2027-01-02T10:00:00Z", "old_value": "none", "new_value": "low", "actor": "u-agents"}]
        self.state["comments"]["item-1"] = [{"id": "c-0", "created_at": "2027-01-03T10:00:00Z", "comment_html": "<p>Priority for the owner: high. t3:a/b</p>"}]
        done = inproc.run(SCRIPT, "priority", "WORK-1", "--put-back", "high", "--from", "low", env=self.env(T3_STATE_DB=str(home / "userdata/statev2.sqlite")))
        self.assertEqual((done.returncode, json.loads(done.stdout), self.state["items"][0]["priority"]), (0, [], "high"), done.stderr)
        self.assertNotIn("An agent changed", self.state["comments"]["item-1"][-1]["comment_html"])

    def test_the_notes_of_the_board_page_count_as_the_owners(self):
        def load(name):
            loader = importlib.machinery.SourceFileLoader(name.replace("-", "_"), str(SCRIPT.with_name("executable_" + name)))
            module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
            loader.exec_module(module)
            return module
        page, item = load("board-page"), load("plane-item")
        for choice, priority in (("now", "medium"), ("now", "high"), ("now", "urgent"), ("later", "low")):
            found = item.OWNER_PRIORITY.match(page._choice_comment(choice, "2 January 2027", priority))
            self.assertEqual(found and found[2], priority)
        self.assertIsNone(item.OWNER_PRIORITY.match(page._choice_comment("now", "2 January 2027")))
        # The whole decision of the page, also where it has no priority to change.
        for choice, before, after in (("now", "none", "medium"), ("now", "high", "high"), ("now", "urgent", "urgent"), ("later", "low", "low"), ("later", "urgent", "low")):
            base = {"WORK-1": {"writable": True, "project": "WORK", "uuid": "item-1", "priority": before, "state": "s-todo", "group": "unstarted", "content_sha": "x"}}
            done = page.plan_apply(base, {"schema": page.SCHEMA_VERSION, "picks": {"WORK-1": choice}, "sentAt": "2027-01-02T10:00:00Z"}, [], "2 January 2027")["actions"][0]
            self.assertEqual(done["new_priority"], after)
            matched = item.OWNER_PRIORITY.match(done["comment"])
            self.assertEqual((matched[2], matched[3]), (after, "2027-01-02T10:00:00Z"), (choice, before))

    def test_a_quoted_note_is_not_the_owners_word(self):
        self.state["items"][0].update(priority="low", created_at="2026-12-01T10:00:00Z", created_by="u-owner")
        notes = ["Earlier: Priority for the owner: urgent. t3:a/b", "Priority for the owner: urgent. t3:a/b was the note I found.", "Priority for the owner: urgent. off-t3: phone. That is the note I found.", "Priority for the owner: urgent.", "Later: owner's choice, 2 January 2027, on the board page. Priority for the owner: low."]
        self.state["comments"]["item-1"] = [{"id": str(n), "created_at": "2027-01-0%dT10:00:00Z" % (n + 2), "comment_html": "<p>%s</p>" % text} for n, text in enumerate(notes)]
        read = json.loads(inproc.run(SCRIPT, "priority", "WORK-1", env=self.env()).stdout)
        self.assertEqual([(e["to"], e["by"]) for e in read["events"]], [("low", "owner")])

    def test_a_note_in_a_block_quote_is_not_the_owners_word(self):
        home = Path(self.tmp.name) / ".t3"
        t3_store.add(home, "orchestration_v2_projection_messages", message_id="b", thread_id="a", role="user", created_at="2027-01-02T10:00:00.000Z", payload_json=json.dumps({"createdBy": "user", "text": "low"}))
        t3_store.add(home, "orchestration_v2_projection_messages", message_id="c", thread_id="a", role="user", created_at="2027-01-03T10:00:00.000Z", payload_json=json.dumps({"createdBy": "user", "text": "urgent"}))
        self.state["items"][0].update(priority="urgent", created_at="2026-12-01T10:00:00Z", created_by="u-owner")
        old = "<p>Priority for the owner: low. t3:a/b</p>"
        self.state["comments"]["item-1"] = [
            {"id": "1", "created_at": "2027-01-02T10:00:00Z", "comment_html": old},
            {"id": "2", "created_at": "2027-01-03T10:00:00Z", "comment_html": "<p>Priority for the owner: urgent. t3:a/c</p>"},
            {"id": "3", "created_at": "2027-01-04T10:00:00Z", "comment_html": "<blockquote>%s</blockquote>" % old}]
        read = json.loads(inproc.run(SCRIPT, "priority", "WORK-1", env=self.env()).stdout)
        self.assertEqual([e["to"] for e in read["events"]], ["low", "urgent"])

    def test_newest_change_is_one_small_read(self):
        for day, item in zip((3, 9, 5, 1, 2), self.state["items"]):
            item["updated_at"] = "2026-12-0%dT10:00:00Z" % day
        result = inproc.run(SCRIPT, "list", "WORK", "--newest", env=self.env())
        self.assertEqual((result.returncode, result.stdout), (0, "2026-12-09T10:00:00Z\n"), result.stderr)
        self.assertEqual(sum(path.endswith("/issues/") for _, path in self.state["requests"]), 1)

    def test_board_cache_fresh_pure_rules(self):
        loader = importlib.machinery.SourceFileLoader("plane_item_cache_pure", str(SCRIPT))
        mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(mod)
        base = {"project_id": "p-1", "updated_at": "2027-01-02T09:00:00Z", "total_count": 10, "saved_at": 1000.0, "entries": [], "states": [], "labels": []}
        self.assertTrue(mod.board_cache_fresh(base, "p-1", "2027-01-02T09:00:00Z", 10, 1599.0))
        self.assertFalse(mod.board_cache_fresh(base, "p-1", "2027-01-02T09:00:00Z", 10, 1600.0))
        self.assertFalse(mod.board_cache_fresh(base, "p-1", "2027-01-02T09:00:00Z", 10, 999.0))
        self.assertFalse(mod.board_cache_fresh(base, "p-2", "2027-01-02T09:00:00Z", 10, 1100.0))
        self.assertFalse(mod.board_cache_fresh(base, "p-1", "2027-01-02T09:01:00Z", 10, 1100.0))
        self.assertFalse(mod.board_cache_fresh(base, "p-1", "2027-01-02T09:00:00Z", 9, 1100.0))
        self.assertFalse(mod.board_cache_fresh(base, "p-1", "2027-01-02T09:00:00Z", None, 1100.0))
        self.assertFalse(mod.board_cache_fresh(base, "p-1", "2027-01-02T09:00:00Z", True, 1100.0))
        self.assertFalse(mod.board_cache_fresh({**base, "entries": "bad"}, "p-1", "2027-01-02T09:00:00Z", 10, 1100.0))

    def test_saved_board_list_reuses_unchanged_board_and_invalidates_on_change_delete_ttl_and_full_read(self):
        for n, item in enumerate(self.state["items"]):
            item["updated_at"] = "2027-01-01T10:0%d:00Z" % n
        card_id = "a" * 32
        self.state["comments"]["item-4"] = [{"id": "c-wait", "created_at": "2027-01-01T10:03:00Z", "comment_html": f"<p>Waits for: owner, until card {card_id}</p>"}]
        home = Path(self.tmp.name) / ".t3"
        self.ended_review(home)
        t3_store.add(home, "orchestration_v2_projection_threads", thread_id="th-1", created_at="01", title="th-1",
                     archived_at=None, deleted_at=None, payload_json="{}")
        t3_store.add(home, "orchestration_v2_projection_messages", message_id="m1", thread_id="th-1", role="user",
                     created_at="2027-01-01T10:00:00Z", payload_json=json.dumps({"createdBy": "agent", "text": "Job: WORK-1"}))
        t3_store.add(home, "orchestration_v2_projection_runs", thread_id="th-1", status="completed", completed_at="01", payload_json="{}")
        t3_store.add(home, "workflow_steps", run_id=card_id, name="ask", status="completed", result_json="{}")
        env = self.env(XDG_STATE_HOME=self.tmp.name, AGENT_COORDINATOR_THREAD_ID="co")
        def run_list(*extra_args):
            self.state["requests"].clear()
            r = inproc.run(SCRIPT, "list", "WORK", "--leads", "--assignments", "--json", "--chat", "th-1", *extra_args, env=env)
            self.assertEqual(r.returncode, 0, r.stderr)
            reqs = [path for _, path in self.state["requests"]]
            return json.loads(r.stdout), reqs, self.rows()[-1].get("board_cache")
        first, reqs1, c1 = run_list()
        self.assertEqual(c1, "miss")
        self.assertGreater(sum(p.endswith("/issues/") for p in reqs1), 1)
        by_key = lambda board: {j["key"]: j for j in board["jobs"]}
        self.assertIn("th-1", by_key(first)["WORK-1"]["workers"])
        self.assertIn(card_id, by_key(first)["WORK-4"]["handoff"])
        self.assertFalse(by_key(first)["WORK-4"].get("released"))
        second, reqs2, c2 = run_list()
        self.assertEqual((c2, second), ("hit", first))
        self.assertEqual(sum(p.endswith("/issues/") for p in reqs2), 1)
        self.assertEqual(sum(p.endswith("/states/") or p.endswith("/labels/") for p in reqs2), 0)
        t3_store.add(home, "orchestration_v2_projection_messages", message_id="m2", thread_id="th-1", role="user",
                     created_at="2027-01-01T10:06:00Z", payload_json=json.dumps({"createdBy": "agent", "senderThreadId": "co", "text": "Job: WORK-3"}))
        t3_store.add(home, "workflow_steps", run_id=card_id, name="reply", status="completed",
                     result_json=json.dumps({"ok": True, "release": True}))
        moved, reqs_moved, c_moved = run_list()
        self.assertEqual(c_moved, "hit")
        self.assertEqual(sum(p.endswith("/issues/") for p in reqs_moved), 1)
        self.assertNotIn("th-1", by_key(moved)["WORK-1"]["workers"])
        self.assertIn("th-1", by_key(moved)["WORK-3"]["workers"])
        self.assertEqual(by_key(moved)["WORK-4"]["handoff"], "")
        self.assertFalse(by_key(moved)["WORK-4"]["waits_for_owner"])
        self.assertTrue(by_key(moved)["WORK-4"].get("released"))
        self.state["items"][0]["priority"] = "urgent"
        self.state["items"][0]["updated_at"] = "2027-01-01T10:10:00Z"
        third, _, c3 = run_list()
        self.assertEqual(c3, "miss")
        self.assertEqual(by_key(third)["WORK-1"]["priority"], "urgent")
        self.state["items"] = [i for i in self.state["items"] if i["sequence_id"] != 2]
        fourth, _, c4 = run_list()
        self.assertEqual(c4, "miss")
        self.assertNotIn("WORK-2", by_key(fourth))
        fifth, reqs5, c5 = run_list("--priorities-since", "2027-01-01T00:00:00Z")
        self.assertEqual(c5, "full")
        self.assertGreater(sum(p.endswith("/issues/") for p in reqs5), 1)
        cache_file = self.log.parent / "plane-board-cache" / (PROJECT + ".json")
        cache_file.write_text("{corrupt")
        _, _, c6 = run_list()
        self.assertEqual(c6, "miss")
        saved = json.loads(cache_file.read_text())
        saved["saved_at"] -= 601
        cache_file.write_text(json.dumps(saved))
        _, _, c7 = run_list()
        self.assertEqual(c7, "miss")

    def ended_review(self, store):
        t3_store.add(store, "workflow_runs", run_id="ended", workflow="review", status="completed", ended_at="01", input_json="{}")

    def env(self, **extra):
        env = {**self.reviewers.env, "PLANE_BASE_URL": "http://127.0.0.1:%d" % self.server.server_address[1], "PLANE_API_KEY": KEY,
               "PLANE_ITEM_LOG": str(self.log), "HOME": self.tmp.name, "SEAT_MODELS_BIN": "false",
               "GITEA_API_URL": "http://127.0.0.1:1/api/v1", "GITEA_TOKEN": "test-gitea-token"}
        env.update(extra)
        return env

    def run_script(self, *args, **env):
        return inproc.run(SCRIPT, *args, timeout=60, env=self.env(**env))

    def rows(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_nightly_timeout_without_a_summary_names_the_unfinished_test(self):
        parse = runpy.run_path(str(SCRIPT))["nightly_failures"]
        lines = ['nightly case: ["test_a.T.test_busy", "running test_busy"]\n', "kgate: interrupted (SIGTERM)\n"]
        self.assertEqual(list(parse(lines)), ["test_a.T.test_busy"])
        self.assertEqual(parse(["FAIL setup (exit 1, 4s)"]), {"setup": "suite failed"})

    def test_nightly_disconnect_reports_only_what_reached_the_log(self):
        parse = runpy.run_path(str(SCRIPT))["nightly_failures"]
        lines = ["kgate[kgate-123-45]: running [scripts/ci-linux.sh]", "kgate: connection lost"]
        self.assertEqual(parse(lines), {"Linux check": "no further test output recorded"})
        lines.insert(1, 'nightly case: ["suite / test_file.T.test_bad", "running test_bad"]')
        self.assertEqual(parse(lines), {"suite / test_file.T.test_bad": "running test_bad"})

    def test_nightly_keeps_unrelated_failures_alongside_named_cases(self):
        parse = runpy.run_path(str(SCRIPT))["nightly_failures"]
        lines = ["FAIL tests/retired (exit 1, 1.0s)", "FAIL vouch-pass-string (exit 1, 1.0s)",
                 "FAIL node-and-bun-tests (exit 1, 1.0s)", "FAIL pi-terminal (exit 1, 1.0s)",
                 "FAIL tests/other (exit 1, 1.0s)"]
        cases = ["tests/retired / test_retired.T.test_stop", "Node first", "Terminal second"]
        lines.extend("nightly case: " + json.dumps([case, "last step"]) for case in cases)
        self.assertCountEqual(parse(lines), [*cases, "vouch-pass-string", "tests/other"])

    def test_nightly_failure_repeats_on_the_same_item(self):
        log = Path(self.tmp.name) / "run.log"
        prefix = "tests/workflows / test_land.Land.test_stop_" + "x" * 184
        names = [prefix + suffix for suffix in ("a", "b")]
        log.write_text("FAIL tests/workflows (exit 1, 20s)\nERROR: test_stop (test_land.Land.test_stop)\n" +
                       "".join("nightly case: " + json.dumps([name, "land: waiting for full-ci"]) + "\n" for name in names))
        for revision in ("a", "b"):
            result = self.run_script("nightly", "WORK", "--log", str(log), "--revision", revision * 40)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.state["items"]), 7)
        for index, name in enumerate(names, 6):
            item = self.state["items"][index - 1]
            self.assertEqual(item["name"], "Nightly Linux failure in " + name)
            self.assertIn("waiting for full-ci", item["description_html"])
            self.assertEqual(item["priority"], "low")
            self.assertIn("b" * 40, self.state["comments"][f"item-{index}"][0]["comment_html"])

    def test_one_direct_read_and_legacy_fallback(self):
        self.assertEqual(self.run_script("exists", "work-5").returncode, 0)
        self.assertEqual(self.state["requests"], [("GET", "/api/v1/workspaces/personal/work-items/WORK-5/")])
        self.state["legacy"] = True
        self.assertEqual(self.run_script("exists", "WORK-5").returncode, 0)

    def test_transition_moves_the_item_found_on_a_later_page(self):
        r = self.run_script("transition", "WORK-5", "--state", "In Progress")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.state["patches"], [("item-5", {"state": "s-prog"})])
        self.assertIn("moved", r.stdout)
        self.assertEqual(self.state["items"][4]["state"], "s-prog")
        self.assertEqual(self.state["items"][0]["state"], "s-todo", "no other item is touched")

    def test_project_and_state_names_ignore_case(self):
        r = self.run_script("transition", "work-1", "--state", "done", *HAS)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.state["patches"], [("item-1", {"state": "s-done"})])

    def test_an_item_already_in_the_state_is_left_alone(self):
        self.state["items"][1]["state"] = "s-done"
        r = self.run_script("transition", "WORK-2", "--state", "Done")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.state["patches"], [])
        self.assertIn("unchanged", r.stdout)
        self.assertEqual(self.rows()[-1]["outcome"], "unchanged")

    def test_unknown_state_project_and_item_fail_and_say_what_exists(self):
        cases = (("WORK-1", "Blocked", "Todo, In Progress, Done, Cancelled"), ("NOPE-1", "Done", "WORK, OTH"), ("WORK-99", "Done", "no item with sequence number 99"))
        for item, state, expected in cases:
            with self.subTest(item=item, state=state):
                r = self.run_script("transition", item, "--state", state)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn(expected, r.stderr)
        self.assertEqual(self.state["patches"], [])

    def test_a_refused_key_fails_and_the_key_and_titles_are_never_logged_or_printed(self):
        r = self.run_script("transition", "WORK-1", "--state", "Done", PLANE_API_KEY="wrong-key-value")
        self.assertEqual(r.returncode, 1)
        self.assertIn("403", r.stderr)
        row = self.rows()[-1]
        self.assertEqual((row["outcome"], row["error"]), ("failed", "GET /api/v1/workspaces/personal/projects/ answered 403"), "the log keeps the status, not what Plane sent")
        everything = r.stdout + r.stderr + self.log.read_text()
        self.assertNotIn("wrong-key-value", everything)
        self.assertNotIn("secret item title", everything)

    def test_an_unreachable_plane_fails_once_without_retrying(self):
        r = self.run_script("transition", "WORK-1", "--state", "Done", PLANE_BASE_URL="http://127.0.0.1:1")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("could not be reached", r.stderr)

    def test_bad_arguments_exit_2_before_anything_is_sent(self):
        for args in (["transition", "WORK", "--state", "Done"], ["transition", "../x-1", "--state", "Done"], ["transition", "WORK-1", "--state", " "], ["transition", "WORK-1"]):
            with self.subTest(args=args):
                self.assertEqual(self.run_script(*args).returncode, 2)
        self.assertEqual(self.state["requests"], [])

    def test_a_dot_or_empty_workspace_segment_is_refused_before_anything_is_sent(self):
        for slug in ("..", ".", ""):
            with self.subTest(slug=slug):
                r = self.run_script("transition", "WORK-1", "--state", "Done", PLANE_WORKSPACE_SLUG=slug)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn("refusing", r.stderr)
        self.assertEqual(self.state["requests"], [])

    def test_key_is_read_from_1password_when_not_in_the_environment(self):
        helper = Path(self.tmp.name) / "op-helper"
        helper.write_text('#!/bin/sh\n[ "$1" = "op://developer/Plane API token/credential" ] || exit 9\nprintf "%s\\n" "' + KEY + '"\n')
        helper.chmod(0o755)
        env = {k: v for k, v in self.env().items() if k != "PLANE_API_KEY"}
        ok = inproc.run(SCRIPT, "transition", "WORK-1", "--state", "In Progress", timeout=60, env=dict(env, PLANE_ITEM_OP_HELPER=str(helper)))
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        helper.write_text("#!/bin/sh\nexit 1\n")
        bad = inproc.run(SCRIPT, "transition", "WORK-2", "--state", "Done", timeout=60, env=dict(env, PLANE_ITEM_OP_HELPER=str(helper)))
        self.assertEqual(bad.returncode, 1)
        self.assertIn("1Password", bad.stderr)

    def test_log_rows_name_the_action_and_outcome(self):
        self.run_script("transition", "WORK-3", "--state", "Done", *HAS)
        self.run_script("transition", "WORK-3", "--state", "Nope")
        moved, failed = self.rows()
        self.assertEqual((moved["command"], moved["item"], moved["state"], moved["outcome"]), ("transition", "WORK-3", "Done", "moved"))
        self.assertEqual(failed["outcome"], "failed")
        self.assertTrue(all("duration_ms" in r and r["ts"].endswith("Z") and r["script"] == "plane-item" for r in (moved, failed)))

    def test_exists_is_a_read_that_passes_for_a_real_item_on_a_later_page(self):
        r = self.run_script("exists", "WORK-5")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "WORK-5 exists"), r.stdout + r.stderr)
        self.assertEqual([m for m, _ in self.state["requests"] if m != "GET"], [], "exists writes nothing")
        self.assertEqual(self.state["patches"], [])
        row = self.rows()[-1]
        self.assertEqual((row["command"], row["item"], row["outcome"], row["state"]), ("exists", "WORK-5", "exists", None))

    def test_exists_fails_closed_on_a_missing_item_project_key_and_an_unreachable_plane(self):
        cases = ((("exists", "WORK-99"), {}, "no item with sequence number 99"), (("exists", "NOPE-1"), {}, "WORK, OTH"),
                 (("exists", "WORK-1"), {"PLANE_API_KEY": "wrong-key-value"}, "403"),
                 (("exists", "WORK-1"), {"PLANE_BASE_URL": "http://127.0.0.1:1"}, "could not be reached"))
        for args, env, expected in cases:
            with self.subTest(args=args, env=sorted(env)):
                r = self.run_script(*args, **env)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn(expected, r.stderr)
                self.assertNotIn("WORK-99 exists", r.stdout)
                self.assertEqual(self.rows()[-1]["outcome"], "failed")

    def test_exists_refuses_a_malformed_key_before_anything_is_sent(self):
        for key in ("WORK", "../x-1", "WORK-", "-5", "WORK-1x"):
            with self.subTest(key=key):
                self.state["requests"].clear()
                self.assertEqual(self.run_script("exists", key).returncode, 2)
                self.assertEqual(self.state["requests"], [])

    def test_show_prints_state_group_and_every_comment_oldest_first_across_pages(self):
        for n in range(5):  # five comments over pages of two: the script must follow the cursor and sort them
            self.state["comments"].setdefault("item-3", []).append({"id": "c-%d" % n, "comment_html": "<p>note %d &amp; more<br>line two</p>" % n, "created_at": "2026-12-06T10:%02d:00Z" % n})
        r = self.run_script("show", "WORK-3")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        shown = json.loads(r.stdout)
        self.assertEqual((shown["key"], shown["state"], shown["group"]), ("WORK-3", "Todo", "unstarted"))
        self.assertEqual([c["id"] for c in shown["comments"]], ["c-%d" % n for n in range(5)])
        self.assertEqual(shown["comments"][1]["text"], "note 1 & more\nline two", "tags removed, entities unescaped, the break kept")
        self.assertEqual([m for m, _ in self.state["requests"] if m != "GET"], [], "show writes nothing")
        row = self.rows()[-1]
        self.assertEqual((row["command"], row["outcome"]), ("show", "shown"))
        self.assertNotIn("note 1", self.log.read_text(), "the log never holds comment text")

    def test_show_no_comments_does_not_read_them(self):
        r = self.run_script("show", "WORK-1", "--no-comments")
        self.assertEqual((r.returncode, json.loads(r.stdout)["comments"]), (0, []), r.stdout + r.stderr)
        self.assertFalse([p for _, p in self.state["requests"] if p.endswith("/comments/")])

    def test_show_exits_3_when_the_project_or_item_is_missing_and_1_when_plane_cannot_be_read(self):
        cases = ((("show", "WORK-99"), {}, 3), (("show", "NOPE-1"), {}, 3), (("show", "WORK-1"), {"PLANE_API_KEY": "wrong-key-value"}, 1),
                 (("show", "WORK-1"), {"PLANE_BASE_URL": "http://127.0.0.1:1"}, 1), (("exists", "WORK-99"), {}, 1))
        for args, env, code in cases:
            with self.subTest(args=args, env=sorted(env)):
                r = self.run_script(*args, **env)
                self.assertEqual(r.returncode, code, r.stdout + r.stderr)
                self.assertEqual(r.stdout.strip(), "", "nothing on stdout when it did not read")

    def test_handoff_cannot_finish_an_unmet_goal(self):
        for report in ("Missed: two of five", "Search results.\nMissed: two of five",
                       "Waits for: our next try, until 2027-01-02"):
            with self.subTest(report=report):
                r = self.run_script("transition", "WORK-1", "--state", "Done", "--owner-has", report)
                self.assertEqual(r.returncode, 1, r.stdout)
        self.assertFalse(self.state["patches"])
        self.assertFalse(self.state["comments"])

    def test_handoff_wait_before_a_lead_still_blocks_closing(self):
        text = "Waits for: next try, until 2027-01-02\n  Given to: mcp:active"
        result = self.run_script("transition", "WORK-1", "--state", "Done", "--owner-has", text)
        self.assertIn("Keep the goal open", result.stderr)
        self.assertIn("Waits for: count: WHAT, until YYYY-MM-DD", result.stderr)
        self.assertFalse(self.state["patches"])
        self.assertFalse(self.state["comments"])

    def test_handoff_quoted_wait_is_removed_from_old_lists(self):
        words = "Waits for Michael: rack photos (card 12345678)\nWaits for: delivery: rack, until 2027-01-02"
        result = self.new("--said", "off-t3: meeting", "--words", words)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.state["items"][-1]["updated_at"] = "2026-01-01"
        prior = {"WORK-6": dict(key="WORK-6", updated_at="2026-01-01", request=True, words="1",
                                card="12345678", handoff=words.splitlines()[1])}
        board = inproc.run(SCRIPT, "list", "WORK", "--handoffs", input=json.dumps(prior), env=self.env())
        row = next(row for row in json.loads(board.stdout) if row["key"] == "WORK-6")
        self.assertEqual((row["handoff"], row["card"]), ("", ""))
        listed = json.loads(self.run_script("list", "WORK", "--json").stdout)
        self.assertFalse(next(r for r in listed if r["key"] == "WORK-6")["waits_for_owner"])

    def test_handoff_legacy_card_survives_a_new_request(self):
        self.state["items"][0]["description_html"] = (
            "<p>Waits for Michael: rack photos (card 12345678)</p><p>Finished when: ready</p>"
            "<p>Extra request</p><p>Said: off-t3: call</p><p>Finished when, also: checked</p>")
        board = inproc.run(SCRIPT, "list", "WORK", "--handoffs", input="{}", env=self.env())
        row = next(row for row in json.loads(board.stdout) if row["key"] == "WORK-1")
        self.assertEqual(row["card"], "12345678")

    def test_handoff_assignment_survives_a_clarification(self):
        lead = "Given to: mcp:active"
        result = self.new("--said", "off-t3: meeting", "--words", "Check requests", finish="Report results\n" + lead)
        self.assertEqual(result.returncode, 0, result.stderr)
        added = self.run_script("add", "WORK-6", "--said", "off-t3: call",
                                "--words", "One example\nWaits for: answer, until WORK-2")
        self.assertEqual(added.returncode, 0, added.stderr)
        board = inproc.run(SCRIPT, "list", "WORK", "--handoffs", input="{}", env=self.env())
        row = next(row for row in json.loads(board.stdout) if row["key"] == "WORK-6")
        self.assertEqual(row["handoff"], lead)

    def test_handoff_wait_in_finish_field_survives_new_words(self):
        wait = "Waits for: count: missed checks, until 2027-01-02"
        result = self.new("--said", "off-t3: meeting", "--words", "Count misses", finish=wait)
        self.assertEqual(result.returncode, 0, result.stderr)
        added = self.run_script("add", "WORK-6", "--said", "off-t3: call",
                                "--words", "Given to: mcp:example")
        self.assertEqual(added.returncode, 0, added.stderr)
        board = inproc.run(SCRIPT, "list", "WORK", "--handoffs", input="{}", env=self.env())
        row = next(row for row in json.loads(board.stdout) if row["key"] == "WORK-6")
        self.assertEqual(row["handoff"], wait)

    def test_handoff_separate_paragraph_and_pasted_fields(self):
        for n, words in enumerate(("More words", "Finished when: ready\nWaits for: answer, until WORK-2",
                                   "Finished when: copied\n\nGiven to: mcp:example\n\nMore"), 6):
            result = self.new("--said", "off-t3: call", "--words", "Check requests",
                              finish="Check hourly\n\nGiven to: mcp:active")
            self.assertEqual(result.returncode, 0, result.stderr)
            added = self.run_script("add", f"WORK-{n}", "--said", "off-t3: call", "--words", words)
            self.assertEqual(added.returncode, 0, added.stderr)
        rows = json.loads(self.run_script("list", "WORK", "--leads", "--json").stdout)
        self.assertEqual([r["handoff"] for r in rows[-3:]], ["Given to: mcp:active"] * 3)

    def test_quoted_comment_does_not_change_the_wake(self):
        self.state["comments"]["item-1"] = [
            {"id":"1", "created_at":"1", "comment_html":"Given to: mcp:active"},
            {"id":"2", "created_at":"2", "comment_html":"<p>Owner said “Example<br>Waits for: answer, until WORK-2<br>Given to: mcp:example<br>”</p>"},
            {"id":"3", "created_at":"3", "comment_html":"<blockquote><p>Given to: mcp:quoted</p></blockquote>"}]
        row = json.loads(self.run_script("list", "WORK", "--leads", "--json").stdout)[0]
        self.assertEqual((row["handoff"], row["lead"], row["wake_id"]), ("Given to: mcp:active", "mcp:active", "1"))

    def test_handoff_date_is_not_a_lead(self):
        for lead in ("2027-01-02", "our next try", "mcp:", "mcp:.", "the lead of WORK-9", ""):
            with self.subTest(lead=lead):
                r = self.run_script("comment", "WORK-1", "--text", "Missed: two of five\nGiven to: " + lead)
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertIn("Bad 'Given to:' line", r.stderr)
                r2 = self.run_script("comment", "WORK-1", "--text", "Given to: " + lead)
                self.assertEqual(r2.returncode, 1, r2.stdout)
                self.assertIn("Bad 'Given to:' line", r2.stderr)
        self.assertEqual(self.run_script("comment", "WORK-1", "--text", "Given to: the lead\nWaits for: answer, until card " + "a" * 32).returncode, 1)
        self.assertEqual(self.run_script("comment", "WORK-1", "--text", "Given to: mcp:abc, for part B").returncode, 0)
        self.assertEqual(self.run_script("comment", "WORK-1", "--text", "Given to: mcp:abc: the text").returncode, 0)
        self.assertEqual(len(self.state["comments"]["item-1"]), 2)

    def test_nonexistent_chat_is_not_listed_as_no_job_and_is_reported_unknown(self):
        store = Path(self.tmp.name) / ".t3"
        self.ended_review(store)
        self.state.update(items=items(2, "s-prog"))
        t3_store.add(store, "orchestration_v2_projection_threads", thread_id="mcp:real", created_at="01",
                     title="real", archived_at=None, deleted_at=None, payload_json="{}")
        t3_store.add(store, "orchestration_v2_projection_messages", thread_id="mcp:real", message_id="m1",
                     created_at="01", role="user", payload_json=json.dumps(dict(createdBy="agent", text="Job: WORK-1")))
        t3_store.add(store, "orchestration_v2_projection_runs", thread_id="mcp:real", status="completed",
                     completed_at="01", payload_json="{}")
        self.state["comments"]["item-1"] = [dict(id="1", created_at="01", comment_html="Given to: mcp:real: the text")]
        self.state["comments"]["item-2"] = [dict(id="2", created_at="01", comment_html="Given to: the lead of WORK-9")]
        result = self.run_script("list", "WORK", "--leads", "--json", "--assignments", "--chat", "the", "--chat", "mcp:real",
                                 XDG_STATE_HOME=self.tmp.name, AGENT_COORDINATOR_THREAD_ID="co")
        self.assertEqual(result.returncode, 0, result.stderr)
        board = json.loads(result.stdout)
        self.assertEqual(board["no_job"], [])
        self.assertEqual(board["unknown_chats"], ["the"])
        by_key = {r["key"]: r["lead"] for r in board["jobs"]}
        self.assertEqual(by_key, {"WORK-1": "mcp:real", "WORK-2": ""})

    def test_handoff_example_in_owner_words_is_preserved(self):
        words = "Fix this example\nWaits for: our next try, until 2027-01-02"
        result = self.new("--said", "off-t3: meeting", "--words", words)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(words, json.loads(self.run_script("show", "WORK-6").stdout)["text"])
        board = inproc.run(SCRIPT, "list", "WORK", "--handoffs", input="{}", env=self.env())
        row = next(row for row in json.loads(board.stdout) if row["key"] == "WORK-6")
        self.assertEqual(row["handoff"], "")

    def test_new_request_pasting_a_whole_job_has_no_assignment(self):
        words = ("Copy\n\nSaid: off-t3: example\n\nFinished when: ready\n\n"
                 "Given to: mcp:example\n\nWhat do we do?")
        result = self.new("--said", "off-t3: call", "--words", words)
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = json.loads(self.run_script("list", "WORK", "--leads", "--json").stdout)
        self.assertEqual((rows[-1]["handoff"], rows[-1]["lead"]), ("", ""))

    def test_handoff_example_in_a_routed_part_is_not_a_wait(self):
        example = "Waits for: our next try, until 2027-01-02"
        result = self.new("--said", "off-t3: meeting", "--words", "Fix this example\n" + example,
                          "--elsewhere", example + " => WORK-2")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_handoff_indentation_is_ignored_when_writing_and_reading(self):
        text = "Search failed.\n  Waits for: our next try, until 2027-01-02"
        self.assertEqual(self.run_script("transition", "WORK-1", "--state", "Done", "--owner-has", text).returncode, 1)
        self.assertEqual(self.run_script("comment", "WORK-2", "--text", text).returncode, 1)
        lead = "Given to: mcp:launch:active-lead"
        self.assertEqual(self.run_script("comment", "WORK-2", "--text", "Missed: two of five\n  " + lead).returncode, 0)
        board = inproc.run(SCRIPT, "list", "WORK", "--handoffs", input="{}", env=self.env())
        row = next(row for row in json.loads(board.stdout) if row["key"] == "WORK-2")
        self.assertEqual(row["handoff"], lead)

    def test_missed_result_needs_a_started_try_or_a_real_wait(self):
        self.state["items"][1]["state"] = "s-prog"
        miss = "Missed: evidence in only two of five cases."
        for text in (miss, "Waits for: the next try after the visible-source test missed, until 2027-01-02",
                     "Waits for: 2027-01-02", "Waits for: next try, until WORK-1",
                     "Waits for: next try, until WORK-3", "Waits for: count: failures, until 2027-02-31"):
            with self.subTest(text=text):
                result = self.run_script("comment", "WORK-1", "--text", text)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("Given to:", result.stderr)
        self.assertNotEqual(self.run_script("comment", "WORK-02", "--text", "Waits for: replay, until WORK-2").returncode, 0)
        self.assertFalse(self.state["comments"])
        self.assertTrue(self.rows()[0]["missed"])
        self.assertNotIn("visible-source", self.log.read_text())
        for handoff in ("Given to: " + PROJECT, "Given to: mcp:launch:active-lead", "Given to: thread:delegated-task:command%3Amcp%3Aexample",
                        "Waits for: replay, until WORK-2",
                        "Waits for: answer, until card " + "a" * 32,
                        "Waits for: count: two weeks of alerts, until 2027-01-09",
                        "Waits for: delivery: backup drive, until 2027-01-01T12:00Z",
                        "Waits for: renewal: model allowance, until 2027-01-01T12:00:00Z"):
            result = self.run_script("comment", "WORK-1", "--text", miss + "\n" + handoff)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.state["comments"]["item-1"]), 8)
        self.assertEqual(self.rows()[-1]["handoff"], "renewal")

    def test_handoff_refusal_names_specific_reason_and_logs_handoff_reason(self):
        self.state["states"] = [{"id": "s-backlog", "name": "Backlog", "group": "backlog"}, *STATES]
        self.state["items"][2]["state"] = "s-backlog"
        self.state["items"][3]["state"] = "s-done"
        cases = (
            ("Waits for: blocked, until WORK-3", "WORK-3 is in Backlog (not In Progress).", "target_not_in_progress"),
            ("Waits for: blocked, until WORK-4", "WORK-4 is in Done (not In Progress).", "target_not_in_progress"),
            ("Waits for: blocked, until WORK-99", "WORK-99 does not exist.", "target_not_found"),
            ("Waits for: next try, until WORK-1", "WORK-1 cannot wait on itself.", "self_wait"),
            ("Missed: secret-miss-detail without a next try.", "'Missed:' requires a 'Given to:' or 'Waits for:' line.", "missed_without_handoff"),
            ("Waits for: 2027-01-02", "Unrecognized 'Waits for:' format", "invalid_wait_format"),
            ("Waits for: reply, until tomorrow", "Unrecognized 'Waits for:' target (tomorrow).", "invalid_wait_format"),
            ("Waits for: answer, until card abc123", "Invalid card id in 'Waits for:' (card abc123)", "invalid_wait_format"),
            ("Waits for: blocked, until work-2", "Invalid item key in 'Waits for:' (work-2)", "invalid_wait_format"),
            ("Waits for: secret-category-text, until 2027-01-02", "Date 'Waits for:' must use category 'count:', 'delivery:' or 'renewal:'", "invalid_wait_category"),
            ("Waits for: count: failures, until 2027-02-31", "Invalid date in 'Waits for:' (2027-02-31).", "invalid_wait_date"),
        )
        handoff_help = (
            "Name the new try with 'Given to: THREAD' or use 'Waits for: REASON, until WORK-2' "
            "(another item in progress), 'Waits for: answer, until card FULL_RUN_ID' or "
            "'Waits for: count: WHAT, until YYYY-MM-DD' (also delivery: or renewal:)."
        )
        initial_items = len(self.state["items"])
        for text, expected_msg, expected_reason in cases:
            with self.subTest(reason=expected_reason, text=text):
                before_rows = len(self.rows()) if self.log.exists() else 0
                result = self.run_script("comment", "WORK-1", "--text", text, **self.reader("unused"))
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(result.stderr.count("plane-item:"), 1, result.stderr)
                self.assertIn(expected_msg, result.stderr)
                self.assertIn(handoff_help, result.stderr)
                self.assertIsNone(self.asked())
                self.assertEqual(len(self.rows()), before_rows + 1)
                row = self.rows()[-1]
                self.assertEqual(row["outcome"], "failed")
                self.assertEqual(row["error"], "missing next try or outside wait")
                self.assertEqual(row["handoff_reason"], expected_reason)

        before_rows = len(self.rows()) if self.log.exists() else 0
        bad_given_comment = self.run_script("comment", "WORK-1", "--text", "Given to: bad-lead", **self.reader("unused"))
        self.assertEqual(bad_given_comment.returncode, 1, bad_given_comment.stdout + bad_given_comment.stderr)
        self.assertIn("Bad 'Given to:' line (Given to: bad-lead): use a full chat id", bad_given_comment.stderr)
        self.assertIn(handoff_help, bad_given_comment.stderr)
        self.assertIsNone(self.asked())
        self.assertEqual(len(self.rows()), before_rows + 1)
        self.assertEqual(self.rows()[-1]["handoff_reason"], "invalid_lead_chat_id")
        self.assertEqual(self.rows()[-1]["error"], "invalid lead chat id")

        before_rows = len(self.rows()) if self.log.exists() else 0
        bad_given_add = self.new("--said", "off-t3: meeting", "--words", "Check", finish="Done\nGiven to: bad-lead", **self.reader("unused"))
        self.assertEqual(bad_given_add.returncode, 1, bad_given_add.stdout + bad_given_add.stderr)
        self.assertIn("Bad 'Given to:' line (Given to: bad-lead): use a full chat id", bad_given_add.stderr)
        self.assertIn(handoff_help, bad_given_add.stderr)
        self.assertIsNone(self.asked())
        self.assertEqual(len(self.state["items"]), initial_items)
        self.assertEqual(len(self.rows()), before_rows + 1)
        self.assertEqual(self.rows()[-1]["handoff_reason"], "invalid_lead_chat_id")
        self.assertEqual(self.rows()[-1]["error"], "invalid lead chat id")

        for closing_report in ("Missed: two of five", "Waits for: delivery: drive, until 2027-01-02"):
            with self.subTest(closing_report=closing_report):
                before_rows = len(self.rows()) if self.log.exists() else 0
                res = self.run_script("transition", "WORK-1", "--state", "Done", "--owner-has", closing_report, **self.reader("unused"))
                self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                self.assertIn("Keep the goal open. Report a miss or wait with plane-item comment instead of Done. " + handoff_help, res.stderr)
                self.assertIsNone(self.asked())
                self.assertEqual(len(self.rows()), before_rows + 1)
                self.assertEqual(self.rows()[-1]["handoff_reason"], "finishing_with_miss_or_wait")
                self.assertEqual(
                    self.rows()[-1]["error"],
                    "Keep the goal open. Report a miss or wait with plane-item comment instead of Done. " + handoff_help,
                )

        self.assertEqual(len(self.state["items"]), initial_items)
        self.assertFalse(self.state["comments"])
        self.assertFalse(self.state["patches"])
        log_text = self.log.read_text()
        self.assertNotIn("secret-miss-detail", log_text)
        self.assertNotIn("secret-category-text", log_text)

    def test_comment_handoff_refusal_does_not_call_reader(self):
        handoff_help = (
            "Name the new try with 'Given to: THREAD' or use 'Waits for: REASON, until WORK-2' "
            "(another item in progress), 'Waits for: answer, until card FULL_RUN_ID' or "
            "'Waits for: count: WHAT, until YYYY-MM-DD' (also delivery: or renewal:)."
        )
        self.state["items"][0]["description_html"] = "<p>Finished when: he starts it from his phone</p>"
        note = 'Michael said: "my wife should be able to use it too"\nWaits for: blocked, until WORK-3'
        r = self.run_script("comment", "WORK-1", "--text", note, **self.reader("his wife can start it"))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(r.stderr.count("plane-item:"), 1, r.stderr)
        self.assertEqual(r.stderr.count("WORK-3 is in Todo (not In Progress)."), 1, r.stderr)
        self.assertIn(handoff_help, r.stderr)
        self.assertIsNone(self.asked())
        self.assertFalse(self.state["comments"])
        self.assertFalse(self.state["patches"])
        self.assertEqual(len(self.rows()), 1)
        row = self.rows()[-1]
        self.assertEqual(row["outcome"], "failed")
        self.assertEqual(row["handoff_reason"], "target_not_in_progress")
        self.assertEqual(row["error"], "missing next try or outside wait")
        log_text = self.log.read_text()
        self.assertNotIn("my wife should be able to use it too", log_text)
        self.assertNotIn("his wife", log_text)

        # Widening the finish line and starting the dependency still triggers the first quote hold
        # (proving the earlier rejected wait did not record a prior quote hold).
        self.state["items"][0]["description_html"] = "<p>Finished when: he starts it from his phone and shares access</p>"
        self.state["items"][2]["state"] = "s-prog"
        r2 = self.run_script("comment", "WORK-1", "--text", note, **self.reader("his wife can start it"))
        self.assertEqual(r2.returncode, 1, r2.stdout + r2.stderr)
        self.assertIn("these parts have no place in WORK-1 yet", r2.stderr)
        self.assertIsNotNone(self.asked())
        self.assertEqual(len(self.rows()), 2)
        self.assertEqual(self.rows()[-1]["error"], "parts without a place")
        self.assertFalse(self.state["comments"])
        self.assertFalse(self.state["patches"])

    def test_comment_transport_failure_on_wait_target_does_not_call_reader(self):
        self.state["items"][0]["description_html"] = "<p>Finished when: he starts it from his phone</p>"
        self.state["fail_path"] = "/api/v1/workspaces/personal/work-items/WORK-2/"
        note = 'Michael said: "my wife should be able to use it too"\nWaits for: blocked, until WORK-2'
        r = self.run_script("comment", "WORK-1", "--text", note, **self.reader("his wife can start it"))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIsNone(self.asked())
        self.assertNotIn("handoff_reason", self.rows()[-1])
        self.assertFalse(self.state["comments"])
        self.assertFalse(self.state["patches"])

    def test_add_cannot_start_with_an_empty_wait(self):
        result = self.new("--said", "off-t3: meeting", "--words", "Compare both",
                          finish="Both compared.\nWaits for: next try, until 2027-01-02")
        self.assertIn("Given to:", result.stderr)
        self.assertEqual(len(self.state["items"]), 5)

    def test_comment_posts_escaped_html_paragraphs_with_links_from_stdin_a_file_and_an_argument(self):
        text = "Run a & b <done>\nsecond line https://shartifacts.example/view/abc.\n\nnext paragraph"
        want = '<p>Run a &amp; b &lt;done&gt;<br>second line <a href="https://shartifacts.example/view/abc.">https://shartifacts.example/view/abc.</a></p><p>next paragraph</p>'
        file = Path(self.tmp.name) / "text.md"
        file.write_text(text)
        for args, stdin in ((("comment", "WORK-2", "--text", "-"), text), (("comment", "WORK-2", "--text-file", str(file)), None)):
            with self.subTest(args=args):
                self.state["comments"].clear()
                r = inproc.run(SCRIPT, *args, timeout=60, env=self.env(), input=stdin) if stdin is not None else self.run_script(*args)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual([c["comment_html"] for c in self.state["comments"]["item-2"]], [want])
        self.state["comments"].clear()
        self.assertEqual(self.run_script("comment", "WORK-2", "--text=-starts with a dash").returncode, 0)
        self.assertEqual(self.state["comments"]["item-2"][0]["comment_html"], "<p>-starts with a dash</p>")
        row = self.rows()[-1]
        self.assertEqual((row["command"], row["item"], row["outcome"]), ("comment", "WORK-2", "commented"))
        self.assertNotIn("starts with a dash", self.log.read_text())

    def test_comment_refuses_empty_text_and_a_missing_item_and_writes_nothing(self):
        self.assertEqual(self.run_script("comment", "WORK-2", "--text", "  ").returncode, 2)
        self.assertEqual(self.run_script("comment", "WORK-2").returncode, 2)
        self.assertEqual(self.run_script("comment", "WORK-2", "--text-file", "/nonexistent/file").returncode, 2)
        self.assertEqual(self.run_script("comment", "WORK-99", "--text", "x").returncode, 1)
        self.assertEqual(self.state["comments"], {})

    def test_transition_group_is_a_fallback_only_when_no_state_has_the_name(self):
        for name, group, want in (("Backlog", "unstarted", "s-todo"), ("Started!", "started", "s-prog"), ("Finished", "completed", "s-done"), ("In Progress", "completed", "s-prog")):
            with self.subTest(name=name, group=group):
                self.state["patches"].clear()
                self.state["items"][0]["state"] = "s-other"
                r = self.run_script("transition", "WORK-1", "--state", name, "--group", group, *(HAS if want == "s-done" else ()))
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(self.state["patches"], [("item-1", {"state": want})], "an exact name wins over the group")
        r = self.run_script("transition", "WORK-1", "--state", "Nowhere", "--group", "backlog")
        self.assertEqual(r.returncode, 1, "no state of that name and none in the group")
        r = self.run_script("transition", "WORK-1", "--state", "Nowhere")
        self.assertEqual(r.returncode, 1, "without --group an unknown name still fails")

    def reader(self, *missing, raw=None):
        """The environment of a run whose reader names these parts; `self.asked()` is what it was given."""
        home = Path(self.tmp.name)
        (home / "seat").write_text('import json,sys\nprint(json.dumps({"instanceId":"claudeAgent","model":"test-opus" if sys.argv[2]=="reviewers.opus" else "test-sonnet"}))')
        result = json.dumps({"missing": missing}) if raw is None else raw
        (home / "reader").write_text("import sys,pathlib\npathlib.Path(sys.argv[1]).write_text(sys.stdin.read())\nprint(" + repr(json.dumps({"result": result, "total_cost_usd": 0.02})) + ")")
        (home / "input").unlink(missing_ok=True)
        return {"SEAT_MODELS_BIN": str(home / "seat"), "WORDS_CHECK_RUNNER": f"{sys.executable} {home / 'reader'} {home / 'input'}"}

    def asked(self):
        file = Path(self.tmp.name) / "input"
        return json.loads(file.read_text()) if file.exists() else None

    def new(self, *more, finish="Options compared", stdin=None, **env):
        return inproc.run(SCRIPT, "add", "WORK", "--title", "Compare", "--finished-when", finish, "--who", "lead", *more, input=stdin, env=self.env(**env))

    def store(self, *rows):
        """A made-up chat `t`: (author, text) in order, m0, m1, ... An agent's turn is a reply."""
        for n, (by, text) in enumerate(rows):
            t3_store.add(Path(self.tmp.name) / ".t3", "orchestration_v2_projection_messages", message_id="m%d" % n, thread_id="t", role="assistant" if by == "agent" else "user",
                         created_at="2026-12-25T01:%02d:00.000Z" % n, payload_json=json.dumps({"createdBy": by, "text": text}))

    def test_a_part_without_a_place_keeps_the_task_from_being_saved_and_goes_to_the_writer_only(self):
        r = self.new("--said", "off-t3: meeting", "--words", "Compare both and explain the risks", **self.reader("explain the risks"))
        self.assertEqual((r.returncode, r.stdout, len(self.state["items"])), (1, "", 5))
        self.assertIn("explain the risks", r.stderr)
        self.assertIn("--elsewhere", r.stderr)
        row = self.rows()[-1]
        self.assertEqual((row["outcome"], row["comparison"], row["missing_count"], row["cost_usd"], row["model"]), ("failed", "missing", 1, 0.02, "test-opus"))
        self.assertNotIn("risks", self.log.read_text())
        self.assertEqual((self.asked()["owner_words"], self.asked()["finish_line"]), ("Compare both and explain the risks", "Finished when: Options compared"))

    def test_a_hold_that_an_honest_try_does_not_clear_saves_the_task_with_the_open_part_named(self):
        ask = ("--said", "off-t3: meeting", "--words", "Compare both and explain the risks")
        held = self.reader("explain the risks")
        for _ in range(2):
            self.assertEqual((self.new(*ask, **held).returncode, len(self.state["items"])), (1, 5), "the same text again is no try")
        other = self.run_script("add", "WORK", "--title", "The risks", "--who", "lead", "--finished-when", "Risks written down", *ask, **held)
        self.assertEqual(other.returncode, 1, "a second task from the same message has a first try of its own")
        r = self.new(*ask, finish="Options compared with their dangers", **held)
        self.assertEqual((r.returncode, r.stdout), (0, "WORK-6 added\n"))
        self.assertIn("explain the risks", r.stderr)
        self.assertIn("<p>No place yet: explain the risks</p>", self.state["items"][-1]["description_html"])
        self.assertEqual((self.rows()[-1]["comparison"], self.rows()[-1]["outcome"]), ("saved with open parts", "added"))
        self.assertNotIn("risks", self.log.read_text())
        for said, words in (("off-t3: meeting", "Another ask"), ("off-t3: another meeting", ask[3]), ask[1::2]):
            self.assertEqual(self.new("--said", said, "--words", words, finish="Else", **held).returncode, 1, "a new ask, or one that was saved, starts anew")
        self.state["reject_add"] = True
        r = self.new(*ask, finish="Something else again", **held)
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("saved", r.stderr, "Plane refused it")

    def test_words_that_somebody_else_added_meanwhile_stay(self):
        env = self.reader()
        slow = Path(self.tmp.name) / "reader"
        slow.write_text("import urllib.request,json\nurllib.request.urlopen(urllib.request.Request(%r, method='PATCH', headers={'X-API-Key': %r}, data=json.dumps({'description_html': '<p>added meanwhile</p>'}).encode()))\n" % (
            self.env()["PLANE_BASE_URL"] + BASE + PROJECT + "/issues/item-1/", KEY) + slow.read_text())
        self.assertEqual(self.run_script("add", "WORK-1", "--said", "off-t3: meeting", "--words", "her phone too", "--finished-when", "both phones", **env).returncode, 0)
        self.assertTrue(self.state["items"][0]["description_html"].startswith("<p>added meanwhile</p><blockquote><p>her phone too</p></blockquote>"))

    def test_two_agents_that_add_words_at_once_both_keep_them(self):
        env = self.env(**self.reader())
        runs = [subprocess.Popen([sys.executable, str(SCRIPT), "add", "WORK-1", "--said", "off-t3: meeting", "--words", "ask number %d" % n, "--finished-when", "it works"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for n in range(4)]
        for run in runs:
            run.communicate(timeout=30)
            self.assertEqual(run.returncode, 0)
        text = self.state["items"][0]["description_html"]
        self.assertEqual([n for n in range(4) if "ask number %d" % n not in text], [])

    def test_a_task_with_an_open_part_can_be_commented(self):
        self.state["items"][-1]["description_html"] = "<p>Finished when: x</p><p>No place yet: explain the risks</p>"
        self.run_script("comment", "WORK-5", "--text", 'Michael said "explain the risks" again', **self.reader())
        self.assertEqual(self.asked()["places"], "No place yet: explain the risks (named on the item as open)")

    def test_a_part_that_stands_elsewhere_is_checked_and_stays_readable_in_the_task(self):
        self.store(("user", "Why do tests sleep? Ban it. Also paint the shed and book a train."), ("agent", "They sleep because 246 old waits were **allowed** to stay."))
        self.state["items"][1]["description_html"] = "<p>private words</p><p>Finished when: the shed is blue</p>"
        told = ("--elsewhere", "why they sleep => answered: 246 old waits were allowed to stay", "--elsewhere", "the shed => WORK-2", "--elsewhere", "the train => left out: he took it back")
        r = self.new("--said", "t3:t/m0", *told, finish="No test sleeps in real time", **self.reader())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Finished when: No test sleeps in real time", self.state["items"][-1]["description_html"])
        self.assertIn('the shed => WORK-2 (what that item delivers: "secret item title 2. Finished when: the shed is blue")', self.asked()["places"], "the reader sees whether the part is really there")
        saved = self.state["items"][-1]["description_html"]
        for line in ("Elsewhere: why they sleep =&gt; answered: 246 old waits were allowed to stay", "Elsewhere: the shed =&gt; WORK-2", "Elsewhere: the train =&gt; left out: he took it back"):
            self.assertIn(line, saved)
        self.assertEqual(self.rows()[-1]["elsewhere"], 3)
        self.assertNotIn("the shed is blue", saved + self.log.read_text())
        ask = ("--said", "off-t3: meeting", "--words", "paint it", "--elsewhere", "paint it => WORK-2")
        self.assertEqual(self.new(*ask, **self.reader("paint it")).returncode, 1)
        self.state["items"][1]["description_html"] += "<p>Finished when, also: the door is painted</p>"
        self.assertEqual(self.new(*ask, **self.reader("paint it")).returncode, 0, "the named item was widened: that is a try too")

    def test_a_place_that_is_not_there_is_refused_before_the_reader_is_asked(self):
        self.store(("agent", "This was said before he asked it"), ("user", "Why do tests sleep?"), ("agent", "I will look into it. That is unsafe to use here."), ("agent", "Legacy test debt. Waits > 5 seconds go."))
        for place, code in (("answered: safe to use here", 2), ("answered: Waits < 5 seconds go", 2), ("answered: because of the old waits", 2), ("answered: This was said before he asked", 2), ("WORK-99", 1), ("later", 2), ("left out:", 2)):
            with self.subTest(place):
                r = self.new("--said", "t3:t/m1", "--elsewhere", "why => " + place, **self.reader())
                self.assertEqual((r.returncode, len(self.state["items"]), self.asked()), (code, 5, None), r.stderr)
                self.assertNotIn("old waits", self.log.read_text(), "a private answer is never logged")
        t3_store.add(Path(self.tmp.name) / ".t3", "orchestration_v2_projection_messages", message_id="other", thread_id="u", role="assistant", created_at="2026-12-25T02:00:00.000Z", payload_json=json.dumps({"text": "Said in another chat"}))
        other = self.new("--said", "t3:u/m1", "--words", "Why do tests sleep?", "--elsewhere", "why => answered: Said in another chat", **self.reader())
        self.assertEqual(other.returncode, 2, "the message is not of that chat")
        own = self.run_script("add", "WORK-2", "--said", "off-t3: meeting", "--words", "her phone too", "--elsewhere", "her phone => work-2", **self.reader())
        self.assertEqual((own.returncode, self.state["patches"]), (2, []), "an item is not its own other place")
        self.state["items"][2]["state"] = "s-gone"
        gone = self.new("--said", "off-t3: meeting", "--words", "her phone too", "--elsewhere", "her phone => WORK-3", **self.reader())
        self.assertEqual((gone.returncode, len(self.state["items"]), self.asked()), (2, 5, None), "nobody delivers a part on a cancelled item")
        self.assertIn("WORK-3 is cancelled", gone.stderr)
        self.assertEqual(self.new("--said", "t3:t/m1", "--elsewhere", "why => answered: Legacy test debt.", **self.reader()).returncode, 0, "a short answer out of a longer reply")

    def test_later_words_go_into_the_item_with_the_wider_finish_line(self):
        self.state["items"][0]["description_html"] = "<p>start my car by voice, finished when I am home</p><p>Finished when: he starts it from his phone</p>"
        words = ("add", "WORK-1", "--said", "off-t3: meeting", "--words", "my wife should be able to use it too")
        r = self.run_script(*words, **self.reader("his wife can start it"))
        self.assertEqual((r.returncode, self.state["patches"]), (1, []))
        self.assertIn("his wife can start it", r.stderr)
        self.assertEqual(self.asked()["finish_line"], "Finished when: he starts it from his phone", "without the words above it")
        r = self.run_script(*words, "--finished-when", "his wife starts it from hers", **self.reader())
        self.assertEqual((r.returncode, r.stdout), (0, "WORK-1 added\n"), r.stderr)
        self.assertEqual(self.asked()["finish_line"], "Finished when: he starts it from his phone\nFinished when, also: his wife starts it from hers")
        self.assertEqual(self.state["items"][0]["description_html"], "<p>start my car by voice, finished when I am home</p><p>Finished when: he starts it from his phone</p><blockquote><p>my wife should be able to use it too</p></blockquote>"
                         "<p>Said: off-t3: meeting</p><p>Finished when, also: his wife starts it from hers</p>")
        self.assertEqual((len(self.state["items"]), self.state["comments"]), (5, {}))
        self.assertEqual(self.run_script(*words, "--title", "x").returncode, 2, "an item that exists keeps its title")
        for state in ("s-done", "s-gone"):
            self.state["items"][0]["state"] = state
            before = len(self.state["patches"])
            closed = self.run_script(*words, "--finished-when", "his wife starts it from hers", **self.reader())
            self.assertEqual((closed.returncode, len(self.state["patches"]), self.asked()), (2, before, None), "nobody works on a closed item")
            self.assertIn("open it again first", closed.stderr)

    def test_a_comment_cannot_hold_the_owners_words_while_the_finish_line_lacks_them(self):
        self.state["items"][0]["description_html"] = "<p>Finished when: he starts it from his phone</p>"
        r = self.run_script("comment", "WORK-1", "--text", "Said: t3:t/m0", **self.reader())
        self.assertEqual((r.returncode, self.asked(), self.state["comments"]), (2, None, {}))
        self.assertIn("plane-item add WORK-1", r.stderr)
        for quote in ('Owner asked: "Can my wife use it too?"', 'Michael, today:\n"my wife should use it too"', "Michael, about 23:50Z: 'my wife's phone too, please'", "Michael asked:\n> my wife should use it too",
                      '"my wife should use it too" \u2014 Michael', "The owner said: \u2018my wife should use it too\u2019", "Michael said: \u2018I\u2019d like my wife to use it\u2019", "> my wife should use it too\n\u2014 Michael"):
            self.assertEqual(self.run_script("comment", "WORK-1", "--text", quote, **self.reader("his wife can start it")).returncode, 1, quote)
        note = "Michael, 25 December: \u201cmy wife should be able to use it too\u201d. The app has no command for it."
        r = self.run_script("comment", "WORK-1", "--text", note, **self.reader("his wife can start it"))
        self.assertEqual((r.returncode, self.state["comments"]), (1, {}))
        self.assertIn("his wife can start it", r.stderr)
        self.assertEqual((self.rows()[-1]["comparison"], self.rows()[-1]["outcome"]), ("missing", "failed"))
        r = self.run_script("transition", "WORK-1", "--state", "Done", "--owner-has", "He starts it. " + note, **self.reader("his wife can start it"))
        self.assertEqual((r.returncode, self.state["comments"].get("item-1", []), self.state["patches"]), (1, [], []), "nor can the closing comment")
        self.store(("user", "close it and add her phone too"))
        for signed in ('Michael said "close it and add her phone too" t3:t/m0', "close it and add her phone too, t3:t/m0"):
            r = self.run_script("transition", "WORK-1", "--state", "Done", "--owner-has", "He starts it.", "--signed-off", signed, **self.reader("her phone"))
            self.assertEqual((r.returncode, self.state["comments"].get("item-1", []), self.state["patches"]), (1, [], []), "nor can the sign-off, with or without quotation marks")
        self.assertEqual(self.run_script("add", "WORK-1", "--said", "off-t3: meeting", "--words", "my wife should be able to use it too", "--finished-when", "his wife starts it from hers", **self.reader()).returncode, 0)
        self.assertEqual(self.run_script("comment", "WORK-1", "--text", note, **self.reader()).returncode, 0)
        self.assertIn("his wife starts it from hers", self.asked()["finish_line"])
        self.assertEqual(self.rows()[-1]["comparison"], "covered")
        self.state["items"][0]["description_html"] = "<p>Finished when: he starts it from his phone</p>"
        second = note + " Again."
        self.assertEqual(self.run_script("comment", "WORK-1", "--text", second, **self.reader("a part")).returncode, 1)
        self.state["items"][0]["description_html"] += "<p>Finished when, also: both phones</p>"
        self.assertEqual(self.run_script("comment", "WORK-1", "--text", second, **self.reader("a part")).returncode, 0, "the item was changed: the note is not stuck")
        self.assertTrue(self.state["items"][0]["description_html"].endswith("<p>No place yet: a part</p>"), "the open part stands in the item")
        self.assertEqual(self.run_script("comment", "WORK-1", "--text", 'Merged. The log says "no space left".', **self.reader("x")).returncode, 0)
        self.assertIsNone(self.asked(), "a note that does not quote the owner costs nothing")

    def test_a_bare_reply_is_read_with_what_it_answers(self):
        question = "1. Compare options? 2. Book a train?"
        self.store(("agent", question), ("user", "Yes to both"))
        self.assertEqual(self.new("--said", "t3:t/m1", **self.reader()).returncode, 0)
        self.assertEqual((self.asked()["owner_words"], self.asked()["was_answering"]), ("Yes to both", question))
        self.assertNotIn(question, self.state["items"][-1]["description_html"] + self.log.read_text())
        self.assertEqual(self.new("--said", "t3:t/m1", "--words", "to both", **self.reader()).returncode, 0)
        self.assertTrue(self.asked()["was_answering"].startswith(question), "a passage too")

    def test_a_passage_is_read_with_the_message_around_it_as_context_only(self):
        cite = "[quote](t3-citation://v1/x?text=%s&comment=%s)"
        self.store(("user", cite % ("Compare+options%3F", "Yes+both+of+them") + cite % ("Book+a+train%3F", "yes+please") + cite % ("Paint+it%3F", "no") + cite % ("Sell+it%3F", "no")))
        for words in ("Yes both of them", "yes please (to the train)", "no"):
            with self.subTest(words):
                r = self.new("--said", "t3:t/m0", "--words", "-", "--priority", "low", stdin=words + "\n", **self.reader())
                self.assertEqual((r.returncode, r.stderr), (0, ""))
                self.assertEqual(self.asked()["owner_words"], words)
                self.assertIn("its other parts are other tasks", self.asked()["was_answering"])
                self.assertIn("[on: Book a train?] yes please", self.asked()["was_answering"])
        saved = len(self.state["items"])
        for words in ("Yes, compare everything", "es both of them", "yes please < 5"):
            r = self.new("--said", "t3:t/m0", "--words", words, **self.reader())
            self.assertEqual((r.returncode, len(self.state["items"])), (2, saved), "only the owner's exact words go on the board")

    def test_a_refused_add_asks_no_reader_and_a_refusal_by_plane_logs_the_cost(self):
        args = ("--said", "off-t3: meeting", "--words", "Compare")
        self.assertEqual(self.new(*args, "--state", "Done", **self.reader()).returncode, 2)
        self.assertIsNone(self.asked())
        self.state["reject_add"] = True
        self.assertEqual(self.new(*args, **self.reader()).returncode, 1)
        self.assertEqual(self.rows()[-1]["cost_usd"], 0.02)

    def test_unavailable_reader_and_switch_keep_the_task(self):
        args = ("--said", "off-t3: meeting", "--words", "Compare both")
        r = self.new(*args, **self.reader(raw="bad"))
        self.assertIn("not checked", r.stderr)
        self.assertEqual((r.returncode, self.state["items"][-1]["name"], self.rows()[-1]["comparison"]), (0, "Compare", "unavailable"))
        switch = Path(self.tmp.name) / ".config/agent-harness/plane-compare.off"
        switch.parent.mkdir(parents=True, exist_ok=True)
        switch.touch()
        r = self.new(*args, "--priority", "low", **self.reader("a part"))
        self.assertEqual((r.returncode, r.stderr, self.asked(), self.rows()[-1]["comparison"]), (0, "", None, "off"))
        self.assertEqual(self.run_script("comment", "WORK-1", "--text", "Said: t3:t/m0", **self.reader("a part")).returncode, 0, "off means that nothing new is refused")
        self.assertEqual(self.new(*args, "--elsewhere", "x => later", **self.reader("a part")).returncode, 0)
        self.state["items"][0]["state"] = "s-done"
        self.assertEqual(self.run_script("add", "WORK-1", *args, **self.reader("a part")).returncode, 0)

    def add(self, *more, project="WORK"):
        return self.run_script("add", project, "--title", "Refunds by text", "--words", "let me text <you> for a refund", "--said", "t3:thread-1/msg-1",
                               "--finished-when", "a text gets the money back", "--who", "the refund lead", *more)

    def test_a_new_item_without_a_priority_gets_low(self):
        for given, saved in (((), "low"), (("--priority", "none"), "low"), (("--priority", "high"), "high")):
            self.assertEqual(self.add(*given).returncode, 0)
            self.assertEqual(self.state["items"][-1]["priority"], saved)

    def test_add_puts_a_request_on_the_board_that_starts_with_the_owners_words_under_its_goal(self):
        r = self.add("--parent", "WORK-2", "--state", "In Progress", "--priority", "high")
        self.assertEqual((r.returncode, r.stdout), (0, "WORK-6 added\n"), r.stdout + r.stderr)
        new = self.state["items"][-1]
        self.assertEqual((new["name"], new["parent"], new["state"], new["priority"]), ("Refunds by text", "item-2", "s-prog", "high"))
        self.assertEqual(new["description_html"], "<p>let me text &lt;you&gt; for a refund</p><p>Said: t3:thread-1/msg-1</p>"
                                                  "<p>Finished when: a text gets the money back</p><p>Who does it: the refund lead</p>")
        self.assertEqual((self.rows()[-1]["item"], self.rows()[-1]["outcome"]), ("WORK-6", "added"))
        self.assertNotIn("refund", self.log.read_text(), "the log never holds an item's text")
        self.assertEqual(self.run_script("add", "WORK-6", "--words", "today", "--said", "t3:thread-1/msg-2, t3:thread-1/msg-1").returncode, 0)
        child = json.loads(self.run_script("show", "WORK-6").stdout)
        self.assertEqual((child["title"], child["text"]), ("Refunds by text", "let me text <you> for a refund\nSaid: t3:thread-1/msg-1\n"
                                                           "Finished when: a text gets the money back\nWho does it: the refund lead\ntoday\nSaid: t3:thread-1/msg-2, t3:thread-1/msg-1"), "a reader sees what the item covers")
        self.assertEqual(child["parent"], {"key": "WORK-2", "title": "secret item title 2", "state": "Todo", "group": "unstarted"})
        self.assertEqual(child["messages"], [{"thread_id": "thread-1", "message_id": "msg-1"}, {"thread_id": "thread-1", "message_id": "msg-2"}])
        self.assertFalse(child["off_t3"])
        self.assertIn("let me text <you> for a refund", child["description"])
        goal = json.loads(self.run_script("show", "WORK-2").stdout)
        self.assertEqual((goal["parent"], goal["children"], goal["messages"], goal["off_t3"]), (None, [{"key": "WORK-6", "title": "Refunds by text", "state": "In Progress", "group": "started"}], [], False))

    def test_add_said_requires_t3_pointer_or_off_t3_and_supports_repeatable_flags(self):
        r = self.run_script("add", "WORK", "--title", "Two pointers", "--words", "do both", "--said", "Main: t3:t-1/m-1.", "--said", "t3:t-2/m-2",
                            "--finished-when", "both work", "--who", "lead")
        self.assertEqual(r.returncode, 0, r.stderr)
        shown = json.loads(self.run_script("show", "WORK-6").stdout)
        self.assertEqual(shown["messages"], [{"thread_id": "t-1", "message_id": "m-1"}, {"thread_id": "t-2", "message_id": "m-2"}])
        self.assertFalse(shown["off_t3"])

        off = self.run_script("add", "WORK", "--title", "External", "--words", "fix bug", "--said", "off-t3: GitHub issue #12",
                              "--finished-when", "bug fixed", "--who", "lead")
        self.assertEqual(off.returncode, 0, off.stderr)
        shown_off = json.loads(self.run_script("show", "WORK-7").stdout)
        self.assertEqual((shown_off["messages"], shown_off["off_t3"]), ([], True))

        # A multiline pasted --said value keeps every pointer on the Said: line instead of dropping line 2+.
        multiline = self.run_script("add", "WORK", "--title", "Multiline", "--words", "do both", "--said", "t3:t-1/m-1\nt3:thread%3Achild/m-2",
                                    "--finished-when", "both work", "--who", "lead")
        self.assertEqual(multiline.returncode, 0, multiline.stderr)
        shown_multi = json.loads(self.run_script("show", "WORK-8").stdout)
        self.assertEqual(shown_multi["messages"], [{"thread_id": "t-1", "message_id": "m-1"}, {"thread_id": "thread%3Achild", "message_id": "m-2"}])

        # Every repeated --said value must carry a valid t3: pointer; a broken second flag is refused without logging the value.
        bad_second = self.run_script("add", "WORK", "--title", "Bad second", "--words", "do both", "--said", "t3:t-1/m-1", "--said", "secret-token-99/m-2",
                                     "--finished-when", "both work", "--who", "lead")
        self.assertEqual(bad_second.returncode, 2)
        self.assertIn("#2", bad_second.stderr)
        self.assertNotIn("secret-token-99", bad_second.stderr)
        self.assertNotIn("secret-token-99", self.log.read_text())

        bad = self.run_script("add", "WORK", "--title", "Bad said", "--words", "do thing", "--said", "in the chat, 24 December",
                              "--finished-when", "done", "--who", "lead")
        self.assertEqual(bad.returncode, 2)
        self.assertIn("t3:<thread_id>/<message_id>", bad.stderr)
        self.assertIn("off-t3:", bad.stderr)

    def test_add_without_options_sends_only_the_title_the_text_and_low_and_a_bad_request_writes_nothing(self):
        self.assertEqual(self.add().returncode, 0)
        self.assertNotIn("parent", self.state["items"][-1])
        self.assertEqual(self.state["items"][-1]["priority"], "low")
        self.assertEqual(self.add(project="WORK 1").returncode, 2)
        self.assertEqual(self.add("--parent", "OTH-1").returncode, 2, "a goal in another project")
        self.assertEqual(self.add("--parent", "WORK-99").returncode, 1)
        self.assertEqual(self.add("--words", " ").returncode, 2, "no words of the owner")
        self.assertEqual(self.add("--state", "Done").returncode, 2, "a new item is not finished")
        self.assertEqual(self.add("--state", "Cancelled").returncode, 2, "nor given up")
        self.assertEqual(len(self.state["items"]), 6)

    def refused(self, *args, says):
        self.state["patches"].clear()
        r = self.run_script("transition", "WORK-1", "--state", *args)
        self.assertEqual((r.returncode, self.state["patches"], self.state["comments"]), (1, [], {}), r.stdout + r.stderr)
        for text in says:
            self.assertIn(text, r.stderr)
        self.assertNotIn("secret item title", self.log.read_text())

    def test_done_is_refused_while_a_part_is_open_and_the_part_is_named(self):
        parts = self.state["items"]
        for n, state in ((1, "s-prog"), (2, "s-done"), (4, "s-gone")):
            parts[n].update(parent="item-1", state=state)
        self.refused("Done", *HAS, says=["WORK-2", "secret item title 2", "In Progress"])
        self.refused("Finished", "--group", "completed", *HAS, says=["WORK-2"])
        self.store(("user", "Drop WORK-1."))
        self.assertEqual(self.run_script("transition", "WORK-1", "--state", "Cancelled", "--signed-off", "drop it t3:t/m0").returncode, 0, "the owner may stop it with a part open")
        parts[1]["state"] = "s-gone"
        self.assertEqual(self.run_script("transition", "WORK-1", "--state", "Done", *HAS).returncode, 0)

    def test_done_is_refused_without_what_the_owner_now_has_and_the_text_becomes_a_comment(self):
        self.refused("Done", says=["--owner-has"])
        self.refused("Done", "--owner-has", " ", says=["--owner-has"])
        r = self.run_script("transition", "WORK-1", "--state", "Done", *HAS)
        self.assertEqual((r.returncode, self.state["patches"]), (0, [("item-1", {"state": "s-done"})]), r.stderr)
        self.assertEqual([c["comment_html"] for c in self.state["comments"]["item-1"]], ["<p>What the owner now has, checked against their words: %s</p>" % HAS[1]])
        self.assertEqual(self.run_script("transition", "WORK-2", "--state", "In Progress", *HAS).returncode, 2, "the text belongs to Done only")

    def test_a_counted_failure_is_done_when_the_newest_monday_page_lets_it_go(self):
        runs = Path(self.tmp.name) / ".local/state/mistakes-report/runs.jsonl"
        runs.parent.mkdir(parents=True)

        def done(*rows):
            runs.write_text("".join(json.dumps(row) + "\n" for row in rows))
            return self.run_script("transition", "WORK-1", "--state", "Done", *HAS)
        fell = {"published": True, "at": "2026-12-07T00:00:00Z", "failures": {"fell": {"WORK-1": [9, 2]}}}
        self.assertEqual(self.run_script("comment", "WORK-1", "--text", "Why.\nCounted by: seen. Harm: high").returncode, 0)
        for rows in ([], [{"published": True}], [fell, {"published": True, "failures": {"fell": {}}}], [{**fell, "published": False}]):
            r = done(*rows)
            self.assertEqual((r.returncode, "does not say that it can be finished" in r.stderr, self.state["patches"]), (1, True, []), rows)
        self.assertEqual(self.run_script("comment", "WORK-1", "--text", "Given to: mcp:b").returncode, 0)
        for early in ("2026-12-06T10:00:59Z", "2026-12-05T00:00:00Z"):
            self.assertEqual(done({**fell, "at": early}).returncode, 1, "the page is from before it was given out again")
        r = done(fell, {"published": False, "failures": {"fell": {}}})
        self.assertEqual((r.returncode, self.state["patches"]), (0, [("item-1", {"state": "s-done"})]), r.stderr)
        self.assertTrue(self.state["comments"]["item-1"][-1]["comment_html"].endswith("<br>Happened 2 times in the week it was finished.</p>"))

    def test_a_state_that_plane_refused_leaves_no_word_that_it_is_finished(self):
        runs = Path(self.tmp.name) / ".local/state/mistakes-report/runs.jsonl"
        runs.parent.mkdir(parents=True)
        self.assertEqual(self.run_script("comment", "WORK-1", "--text", "Counted by: seen").returncode, 0)
        runs.write_text(json.dumps({"published": True, "at": "2026-12-06T10:01:00Z", "failures": {"fell": {"WORK-1": [9, 2]}}}) + "\n")
        self.state["busy"] = True
        done = lambda: self.run_script("transition", "WORK-1", "--state", "Done", *HAS).returncode  # noqa: E731
        self.assertNotEqual(done(), 0)
        self.assertEqual((len(self.state["comments"]["item-1"]), self.state["patches"]), (1, []))
        self.assertEqual((done(), len(self.state["comments"]["item-1"]), len(self.state["patches"])), (0, 2, 1), "a second try goes through")
        self.state["comments"]["item-1"][-1]["created_at"] = "2026-12-06T11:00:00Z"
        self.state["items"][0]["state"] = "s-todo"
        self.assertEqual((done(), len(self.state["comments"]["item-1"])), (1, 2), "opened again: the page from before measured the earlier repair")
        self.state["answer lost"] = True
        r = self.run_script("transition", "WORK-2", "--state", "Done", *HAS)
        self.assertEqual((r.returncode, len(self.state["comments"]["item-2"]), self.state["items"][1]["state"]), (0, 1, "s-done"), "Plane did it and its answer got lost: the comment stays")

    def test_a_counted_failure_that_was_not_measured_closes_only_by_the_owners_word(self):
        self.assertEqual(self.run_script("comment", "WORK-1", "--text", "Counted by: seen").returncode, 0)
        done = lambda *more: self.run_script("transition", "WORK-1", "--state", "Done", *HAS, *more)  # noqa: E731
        r = done()
        self.assertEqual((r.returncode, "--signed-off" in r.stderr), (1, True))
        self.assertEqual((done("--signed-off", " ").returncode, self.run_script("transition", "WORK-1", "--state", "In Progress", "--signed-off", "x").returncode), (2, 2))
        self.assertEqual(self.state["patches"], [])
        self.store(("user", "let it be"))
        self.assertEqual(done("--signed-off", "let it be t3:t/m0").returncode, 0)
        self.assertTrue(self.state["comments"]["item-1"][-1]["comment_html"].endswith("<br>Closed by the owner: let it be t3:t/m0</p>"))

    def cancel(self, item, *more):
        return self.run_script("transition", item, "--state", "Cancelled", *more)

    def test_supplying_words_cannot_turn_an_assistant_reply_into_a_request(self):
        self.store(("user", "Compare"), ("agent", "Will do"))
        for said in ("t3:t/m1", "t3:t/m0 t3:t/m1", "t3:t/missing t3:t/m1", "t3:other/m1"):
            r = self.new("--said", said, "--words", "Will do", **self.reader())
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn("--said", r.stderr)
            append = self.run_script("add", "WORK-1", "--said", said, "--words", "Will do", **self.reader())
            self.assertEqual(append.returncode, 2, append.stderr)
        self.assertEqual(self.state["patches"], [])
        self.assertEqual(len(self.state["items"]), 5)

    def test_stop_must_name_this_item_and_come_from_the_owner(self):
        cases = ("Original request", "Cancel WORK-4.", "Cancel WORK-30.", "Do not cancel WORK-3.",
                 "Cancel WORK-3?", "Continue WORK-3.", "Cancel WORK-3.")
        self.store(*[(None if i == 6 else "user", text) for i, text in enumerate(cases)])
        for i, text in enumerate(cases):
            self.state["items"][2]["state"] = "s-todo"
            with self.subTest(message=text):
                self.assertEqual(self.cancel("WORK-3", "--signed-off", f"Cancel WORK-3. t3:t/m{i}").returncode, 1)
        self.assertEqual((self.state["patches"], self.state["comments"].get("item-3", [])), ([], []))

    def test_explicit_stop_is_a_complete_command(self):
        stop = runpy.run_path(str(SCRIPT))["explicit_stop"]
        for text in ("Cancel WORK-3.", "Please stop work-3!", " Drop WORK-3 "):
            self.assertTrue(stop(text, "WORK-3"))
        for text in ("Cancel WORK-3?", "Do not cancel WORK-3.", "Cancel WORK-30.", "21 yes.", "Cancel WORK-3. Actually wait."):
            self.assertFalse(stop(text, "WORK-3"))

    def test_only_unqualified_numbered_yes_lines_count(self):
        numbers = runpy.run_path(str(SCRIPT))["yes_numbers"]
        self.assertEqual(numbers("1 yes.\n2) Yes!\n3 yes?\n4 no\n5 yes if ready\n6, yes\n7: yes"), {"1", "2", "6", "7"})

    def test_numbered_yes_follows_the_saved_question_and_its_recorded_answer_once(self):
        home = Path(self.tmp.name)
        chat = home / ".t3"
        (chat / "workflows").mkdir(parents=True)
        (chat / "workflows/decision.ts").write_text('const MAIN_THREAD_ID = "t"')
        shot = home / ".local/state/agent-ops/check-ins/t.json"
        shot.parent.mkdir(parents=True)
        needs = []
        for n, (item, choice, mid) in enumerate((("Plane: work-3", "close-both", "m0"), ("WORK-4", "close", "m1"),
                                                 ("WORK-3", "keep", "m2"), ("WORK-2", "cancel", "m0"),
                                                 ("https://example.org/items/work-4/", "drop", "m4")), 1):
            run = f"run-{n}"
            needs.append(dict(n=n, name="decision", runId=run, choices=[dict(value=choice), dict(value="keep")]))
            t3_store.add(chat, "orchestration_v2_projection_messages", message_id=f"m{n-1}", thread_id="t",
                         role="user", created_at=f"2026-12-25T01:0{n}:00Z",
                         payload_json=json.dumps(dict(createdBy="user", creationSource="web", text=f"{n} yes.")))
            question = dict(key=run, item=item, decision=f"Close {item}?", choices=["Close both", "Close", "Keep", "Cancel", "Drop"])
            t3_store.add(chat, "workflow_runs", run_id=run, workflow="decision", status="completed",
                         input_json=json.dumps(question), result_json=json.dumps(dict(key=run, choice=choice, outcome="answered")))
            answer = dict(answeredBy="Main", ownerMessage=mid, choice=choice, answeredAt="2026-12-25T01:05:30Z")
            t3_store.add(chat, "workflow_steps", run_id=run, name="decision", status="completed", result_json=json.dumps(answer))

        def stop(n):
            return self.cancel("WORK-3", "--signed-off", f"{n} yes. t3:t/m{n-1}")

        self.assertEqual(stop(1).returncode, 1)
        self.assertEqual(self.rows()[-1]["error"], "numbered stop evidence unavailable")
        shot.write_text(json.dumps(dict(utc="2026-12-25T01:06:00Z", needs=needs)))
        self.assertEqual(stop(1).returncode, 1, "a replacement list cannot explain an earlier reply")
        self.assertEqual(self.rows()[-1]["error"], "numbered stop list replaced")
        shot.write_text(json.dumps(dict(utc="2026-12-25T01:00:00Z", needs=needs)))
        for n in (2, 3, 4):
            self.assertEqual(stop(n).returncode, 1, n)
        self.assertEqual(self.state["patches"], [])
        self.assertEqual(self.cancel("WORK-2", "--signed-off", "1 yes. t3:t/m0").returncode, 1)
        self.assertEqual(self.rows()[-1]["error"], "numbered stop mismatch")
        result = stop(1)
        self.assertEqual(self.state["patches"], [("item-3", {"state": "s-gone"})])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.run_script("transition", "WORK-3", "--state", "In Progress").returncode, 0)
        self.assertEqual(stop(1).returncode, 1)
        self.assertEqual(len(self.state["comments"]["item-3"]), 1)
        self.state["activities"] = [dict(field="state", old_identifier="s-gone", created_at="2026-12-25T01:04:00Z")]
        self.assertEqual(self.cancel("WORK-4", "--signed-off", "2 yes. t3:t/m1").returncode, 1)
        self.assertEqual(self.rows()[-1]["error"], "stop predates reopening")
        # Fixed card numbers with gaps (e.g. cards 1-4 closed, card 5 is now first in shot['needs']) still authorize stop
        shot.write_text(json.dumps(dict(utc="2026-12-25T01:00:00Z", needs=[needs[4]])))
        self.assertEqual(self.cancel("WORK-4", "--signed-off", "5 yes. t3:t/m4").returncode, 0)

    def test_stop_predating_a_board_reopening_is_refused_without_a_signed_comment(self):
        self.store(("user", "Cancel WORK-3."), ("user", "Cancel WORK-3."))
        self.state["activities"] = [dict(field="state", old_identifier="s-gone", old_value="Cancelled",
                                        new_value="In Progress", created_at="2026-12-25T01:00:30Z")]
        self.assertEqual(self.cancel("WORK-3", "--signed-off", "Cancel WORK-3. t3:t/m0").returncode, 1)
        self.assertEqual(self.state["patches"], [])
        self.assertEqual(self.cancel("WORK-3", "--signed-off", "Cancel WORK-3. t3:t/m1").returncode, 0)

    def test_reopened_item_needs_a_fresh_stop(self):
        self.store(("user", "Cancel WORK-3."), ("user", "Stop work-3!"))
        self.assertEqual(self.cancel("WORK-3", "--signed-off", "Cancel WORK-3. (t3:t/m0)").returncode, 0)
        self.assertEqual(self.run_script("transition", "WORK-3", "--state", "In Progress").returncode, 0)
        self.assertEqual(self.cancel("WORK-3", "--signed-off", "Cancel WORK-3. t3:t/m0.").returncode, 1)
        self.assertEqual(len(self.state["comments"]["item-3"]), 1)
        self.assertEqual(self.cancel("WORK-3", "--signed-off", "Stop work-3! t3:t/m1").returncode, 0)

    def test_an_item_is_cancelled_only_with_a_place_or_the_owners_stop(self):
        r = self.cancel("WORK-1")
        self.assertEqual((r.returncode, "--goes-on" in r.stderr, "--signed-off" in r.stderr), (1, True, True), r.stderr)
        self.assertEqual(self.cancel("WORK-1", "--goes-on", "WORK-1").returncode, 1, "the same item")
        for unnamed in ("dropped by the owner", "dropped by the owner, off-t3: in chat"):
            self.assertEqual(self.cancel("WORK-1", "--signed-off", unnamed).returncode, 1, "no message is named")
        self.store(("user", "Drop WORK-3."), ("agent", "Dropped"))
        for wrong in ("t3:t/m1", "t3:t/m9"):
            r = self.cancel("WORK-1", "--signed-off", "drop it " + wrong)
            self.assertEqual((r.returncode, "could not be confirmed" in r.stderr), (1, True), "an agent's message, or none: " + r.stderr)
        for wrong in (("--goes-on", "later"), ("--signed-off", " "), ("--goes-on", "WORK-2", "--signed-off", "drop it t3:t/m0")):
            self.assertEqual(self.cancel("WORK-1", *wrong).returncode, 2, wrong)
        self.assertEqual(self.run_script("transition", "WORK-1", "--state", "Done", *HAS, "--goes-on", "WORK-2").returncode, 2, "Done means that the goal is met")
        self.assertEqual((self.state["patches"], self.state["comments"].get("item-1", [])), ([], []), "a refusal writes nothing")
        self.assertEqual(self.cancel("WORK-1", "--goes-on", "work-2").returncode, 0)
        self.assertEqual((self.state["comments"]["item-1"][-1]["comment_html"], self.rows()[-1]["closed_by"]), ("<p>Goes on in: WORK-2</p>", "goes-on"))
        self.assertEqual(self.cancel("WORK-3", "--goes-on", "WORK-1").returncode, 1, "nothing goes on in a cancelled item")
        self.assertEqual(self.run_script("transition", "WORK-2", "--state", "Done", *HAS).returncode, 0)
        self.assertEqual(self.cancel("WORK-3", "--goes-on", "WORK-2").returncode, 1, "nothing goes on in a finished item")
        self.state["items"][2]["parent"] = "item-4"
        self.assertEqual(self.cancel("WORK-3", "--goes-on", "WORK-4").returncode, 1, "the goal itself is no next try")
        self.assertEqual(self.cancel("WORK-3", "--signed-off", "drop it t3:t/m0").returncode, 0)
        self.assertEqual((self.state["comments"]["item-3"][-1]["comment_html"], self.rows()[-1]["closed_by"]), ("<p>Closed by the owner: drop it t3:t/m0</p>", "owner"))

    def records(self, closed=(), **requests):
        """What `change intent`, the owner's card, `land` and `change closeout` leave: each request with its item and the answer on its card ("" when it is still open, None without a card), and
        for a request that was sent to be merged how that went."""
        state = Path(self.tmp.name) / "state"
        intents = state / "coordinator/intents"
        intents.mkdir(parents=True, exist_ok=True)
        rows = []
        landed = []
        for number, (request, (item, choice, *merge)) in enumerate(requests.items()):
            (intents / (request + ".json")).write_text(json.dumps({"repo": "owner/app", "plane": "Plane: " + item}))
            if merge:
                run = {"action": "land", "stage": "merge", "run": "land-%d" % number, "repo": "owner/app"}
                pin = {"pr": number, "head": "c%d" % number, "plane": item}
                landed += [{**run, "outcome": "sending", "pins": [pin, {"pr": 99, "head": "c99", "plane": "none"}]}, {**run, "step": "merge", "outcome": merge[0]}]
                review = state / ("coordinator/reviews/owner-app-%d" % number)
                review.mkdir(parents=True, exist_ok=True)
                (review / "1.json").write_text("".join(json.dumps({"type": "round", "head": head, "intent": intent}) + "\n" for head, intent in (("old", "replaced"), (pin["head"], request))))
            if choice is None:
                continue
            rows.append({"workflow": "decision", "stage": "decision", "key": "land-intent-" + request, "outcome": "answered" if choice else "opened", **({"choice": choice} if choice else {})})
        for name, lines in (("agent-ops/workflows.jsonl", rows), ("coordinator/actions.jsonl", landed), ("agent-harness/agent-reports.jsonl", [{"run": request, "stage": "closeout"} for request in closed])):
            (state / name).parent.mkdir(parents=True, exist_ok=True)
            (state / name).write_text("half a li\n" + "".join(json.dumps(line) + "\n" for line in lines))
        return {"XDG_STATE_HOME": str(state)}

    def test_done_is_refused_while_an_approved_request_has_no_final_report(self):
        requests = {"built": ("WORK-1", "approve"), "unbuilt": ("WORK-1", "approve"), "declined": ("WORK-1", "reject"), "waiting": ("WORK-1", ""), "elsewhere": ("WORK-3", "approve")}
        env = self.records(closed=["built"], **requests)
        r = self.run_script("transition", "WORK-1", "--state", "Done", *HAS, **env)
        self.assertEqual((r.returncode, self.state["patches"]), (1, []), r.stdout + r.stderr)
        for text in ("change closeout", "intents/unbuilt.json", "replaced"):
            self.assertIn(text, r.stderr)
        for other in ("built.json", "declined", "waiting", "elsewhere"):
            self.assertNotIn("/" + other, r.stderr)
        self.assertIn("unbuilt", self.rows()[-1]["error"], "the log names the request")
        self.assertEqual(self.run_script("transition", "WORK-2", "--state", "Done", *HAS, **env).returncode, 0, "another item is not held")
        env = self.records(closed=["built", "unbuilt"], **requests)
        self.assertEqual(self.run_script("transition", "WORK-1", "--state", "Done", *HAS, **env).returncode, 0)

    def test_done_is_refused_while_a_merged_request_without_a_card_has_no_final_report(self):
        """Work of the personal bar needs a stored request and no card of the owner, so only the merge says that it went through."""
        requests = {"nocard": ("WORK-1", None, "ok"), "both": ("WORK-1", "approve", "ok"), "notmerged": ("WORK-1", None, "refused"), "elsewhere": ("WORK-3", None, "ok")}
        env = self.records(**requests)
        r = self.run_script("transition", "WORK-1", "--state", "Done", *HAS, **env)
        self.assertEqual((r.returncode, self.state["patches"]), (1, []), r.stdout + r.stderr)
        self.assertEqual([r.stderr.count("intents/%s.json" % name) for name in ("nocard", "both", "notmerged", "elsewhere", "replaced")], [1, 1, 0, 0, 0], r.stderr)
        env = self.records(closed=["nocard", "both"], **requests)
        self.assertEqual(self.run_script("transition", "WORK-1", "--state", "Done", *HAS, **env).returncode, 0)

    def test_done_is_refused_while_a_part_of_a_finished_part_is_open(self):
        for n, parent, state in ((1, 1, "s-done"), (2, 2, "s-gone"), (3, 3, "s-prog")):
            self.state["items"][n].update(parent="item-%d" % parent, state=state)
        self.refused("Done", *HAS, says=["WORK-4", "secret item title 4"])
        self.assertEqual([c["key"] for c in json.loads(self.run_script("show", "WORK-1").stdout)["children"]], ["WORK-2"], "show names the direct children")
        self.state["items"][3]["state"] = "s-done"
        self.state["items"][0]["parent"] = "item-4"  # a loop in Plane must end
        self.state["requests"].clear()
        self.assertEqual(self.run_script("transition", "WORK-1", "--state", "Done", *HAS).returncode, 0)
        self.assertEqual(len([path for _, path in self.state["requests"] if path.endswith("/states/")]), 1, "the states are read once")

    def test_an_agent_report_can_gain_an_owner_request(self):
        def request():
            result = inproc.run(SCRIPT, "list", "WORK", "--handoffs", input="{}", env=self.env())
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)[0]["request"]

        for source in ("meeting", "review of example #123"):
            with self.subTest(source=source):
                item = self.state["items"][0]
                original = "<p>Not Michael's words: found in review</p>"
                item["description_html"] = original
                self.assertTrue(request())
                marked = self.run_script("comment", "WORK-1", "--text", "Request: none")
                self.assertEqual(marked.returncode, 0, marked.stderr)
                self.assertFalse(request())
                self.assertIn("<p>Request: none</p>", item["description_html"])
                item["description_html"] = "<div>" + item["description_html"] + "</div>"
                added = self.run_script("add", "WORK-1", "--said", "off-t3: " + source, "--words", "Keep the existing key",
                                        "--finished-when", "The key is preserved", **self.reader())
                self.assertEqual(added.returncode, 0, added.stderr)
                self.assertTrue(request())
                self.assertNotIn("Request: none", item["description_html"])
                self.assertIn(original, item["description_html"])

    def test_only_recorded_requests_and_decisions_override_the_marker(self):
        def read():
            result = inproc.run(SCRIPT, "list", "WORK", "--handoffs", input="{}", env=self.env())
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)[0]

        item = self.state["items"][0]
        item["description_html"] = "<p>Report</p><p>Request: none</p>"
        before = read()
        self.assertFalse(before["request"])
        result = self.run_script("comment", "WORK-1", "--text", "Merged a fix. The item stays open.")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.state["patches"], [])
        item["description_html"] = "<p>Corrected report<br>Request: none</p>"
        self.assertEqual(read(), before)
        for i, text in enumerate(("Now: owner's choice, 26 December 2026, on the board page.",
                                  "Later: Michael's choice, 24 December 2026, on the backlog page.",
                                  'Michael: "Fix both leaks"', "Said: off-t3: meeting")):
            with self.subTest(text=text):
                # The phone page and direct board comments bypass the comment command.
                self.state["comments"]["item-1"] = [{"id": str(i), "comment_html": "<p>" + text + "</p>"}]
                row = read()
                self.assertTrue(row["request"])
                self.assertNotEqual(row["words"], before["words"])
        note = self.state["comments"]["item-1"][0]
        prior = read()
        note["comment_html"] += "<p>Another request</p><p>Said: off-t3: meeting</p>"
        self.assertNotEqual(read()["words"], prior["words"])
        for record, field in ((note, "comment_html"), (item, "description_html")):
            with self.subTest(field=field):
                record[field] = "<p>Michael: “Fix the<br>leak”</p>"
                prior = read()
                record[field] = "<p>Michael: ‘Fix the leak’</p>"
                self.assertEqual(read()["words"], prior["words"])
                record[field] += "<p>Michael: ‘Replace the valve too’</p>"
                second = read()
                self.assertNotEqual(second["words"], prior["words"])
                record[field] = '<p>Michael: "Fix the leak" "Replace the<br>valve too"</p>'
                self.assertEqual(read()["words"], second["words"])
        item["description_html"] = "<p>Fix the leak</p><p>Said: off-t3: meeting</p>"
        prior = read()
        item["description_html"] += "<p>Fix both</p><p>Said: off-t3: meeting</p>"
        self.assertNotEqual(read()["words"], prior["words"])

    def test_lead_queue_includes_board_position_and_started_handoffs(self):
        self.state["items"][0].update(state="s-prog", sort_order=2.5)
        self.state["items"][1].update(state="s-todo", sort_order=1)
        self.state["items"][2].update(state="s-done")
        self.state["comments"]["item-1"] = [{"id": "1", "created_at": "1", "comment_html": "<p>Given to: lead</p>"}]
        self.state["comments"]["item-2"] = [{"id": "2", "created_at": "2", "comment_html": "<p>Waits for: delivery: drive, until Monday</p>"}]
        result = self.run_script("list", "WORK", "--state", "Todo", "--json", "--leads")
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = json.loads(result.stdout)
        self.assertEqual(rows[0]["handoff"], "Given to: lead")
        self.assertEqual([r["sort_order"] for r in rows[:2]], [2.5, 1])
        self.assertEqual(rows[1]["handoff"], "Waits for: delivery: drive, until Monday")
        self.assertEqual(rows[2]["group"], "completed")
        text = self.run_script("list", "WORK", "--state", "Todo", "--leads")
        self.assertIn("WORK-3", text.stdout, text.stderr)

    def test_leads_exclude_quoted_assignments_and_keep_the_lead_behind_a_wait(self):
        self.state["items"][0]["description_html"] = "<p>Given to: mcp:example</p><p>Said: off-t3: call</p>"
        self.state["items"][1]["description_html"] = (
            "<p>Said: off-t3: call</p><p>Finished when: ready<br>Given to: mcp:active.</p>"
            "<p>Given to: mcp:example</p><p>Said: off-t3: clarification</p>")
        wait = "Waits for: delivery: drive, until 2027-01-01"
        self.state["comments"]["item-2"] = [{"id": "7", "created_at": "1", "comment_html": wait}]
        result = self.run_script("list", "WORK", "--leads", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = json.loads(result.stdout)
        self.assertEqual(rows[0]["lead"], "")
        self.assertEqual(rows[1]["lead"], "mcp:active")
        self.assertEqual(rows[1]["handoff"], wait)
        self.assertEqual(rows[1]["wake_id"], "7")

    def test_delivered_card_releases_its_waiters_without_comments(self):
        self.state["states"] = [*STATES, {"id": "s-back", "name": "Backlog", "group": "backlog"}]
        self.state["items"] = items(8)
        self.state["items"][0]["state"] = "s-prog"
        self.state["items"][5]["description_html"] = "<p>Waits for Michael: choose (card aaaaaaaa)</p>"
        self.state["items"][6]["description_html"] = "<p>Waits for Michael: choose (card eeeeeeee)</p>"
        self.state["items"][7]["state"] = "s-back"
        for n, card in enumerate("aabcdefa", 1):
            prefix = "" if n in (5, 6, 7) else "Given to: mcp:original<br>"
            self.state["comments"][f"item-{n}"] = [dict(id=str(n), created_at="1", comment_html=prefix + "Waits for: answer, until card " + card * 32)]
        before = json.dumps(self.state["comments"])
        path = Path(self.tmp.name) / ".t3/userdata/statev2.sqlite"
        path.parent.mkdir(parents=True)
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE workflow_steps (run_id TEXT, name TEXT, status TEXT, result_json TEXT, started_at TEXT)")
            for card in "abcd":
                db.execute("INSERT INTO workflow_steps VALUES (?, 'reply', 'completed', ?, '1')", (card*32, json.dumps(dict(ok=card != "b", release=card != "c"))))
            db.execute("INSERT INTO workflow_steps VALUES (?, 'reply', 'completed', ?, '1')", ("e"*32, json.dumps(dict(ok=True))))
            db.execute("INSERT INTO workflow_steps VALUES (?, 'log-answered', 'completed', ?, '1')", ("e"*32, json.dumps(dict(answered=True, choice="yes", text="Decision x: yes."))))
            db.execute("INSERT INTO workflow_steps VALUES (?, 'reply', 'completed', ?, '1')", ("f"*32, json.dumps(dict(ok=True))))
            db.execute("INSERT INTO workflow_steps VALUES (?, 'log-answered', 'completed', ?, '1')", ("f"*32, json.dumps(dict(answered=True, choice="dismissed", text="Decision x: dismissed."))))
        result = self.run_script("list", "WORK", "--state", "Todo", "--leads", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = json.loads(result.stdout)
        self.assertEqual([r["handoff"] for r in rows[:2]], ["Given to: mcp:original"] * 2)
        self.assertEqual(rows[1]["group"], "started")
        self.assertTrue(rows[2]["handoff"].endswith("b"*32))
        self.assertTrue(rows[3]["handoff"].endswith("c"*32))
        self.assertEqual(rows[4]["handoff"], "")
        self.assertFalse(rows[5]["waits_for_owner"])
        self.assertEqual(rows[5]["handoff"], "")
        self.assertFalse(rows[6]["waits_for_owner"])
        self.assertTrue(rows[6]["handoff"].endswith("f"*32))
        self.assertEqual(len(rows), 7)
        summary = self.run_script("list", "WORK", "--state", "Todo", "--leads", "--include-backlog", "--json")
        self.assertEqual(json.loads(summary.stdout)[-1]["group"], "backlog")
        plain = self.run_script("list", "WORK", "--state", "Todo", "--json")
        self.assertEqual(plain.returncode, 0, plain.stderr)
        plain_by_key = {r["key"]: r for r in json.loads(plain.stdout)}
        self.assertFalse(plain_by_key["WORK-6"]["waits_for_owner"])
        self.assertTrue(plain_by_key["WORK-7"]["waits_for_owner"])
        self.state["items"][7]["state"] = "s-done"
        self.state["items"][7]["description_html"] = "<p>Waits for Michael: old (card aaaaaaaa)</p>"
        self.state["comments"]["item-6"] = [dict(id="6", created_at="1", comment_html="Waits for: delivery: build, until 2026-12-01")]
        whole = self.run_script("list", "WORK", "--json")
        self.assertEqual(whole.returncode, 0, whole.stderr)
        whole_by_key = {r["key"]: r for r in json.loads(whole.stdout)}
        self.assertFalse(whole_by_key["WORK-6"]["waits_for_owner"])
        self.assertTrue(whole_by_key["WORK-8"]["waits_for_owner"])
        self.state["comments"]["item-6"] = [dict(id="6", created_at="1", comment_html="Given to: mcp:desc-lead")]
        desc_assigned = self.run_script("list", "WORK", "--state", "Todo", "--leads", "--json")
        desc_by_key = {r["key"]: r for r in json.loads(desc_assigned.stdout)}
        self.assertFalse(desc_by_key["WORK-6"]["waits_for_owner"])
        self.assertEqual(desc_by_key["WORK-6"]["group"], "started")
        self.assertEqual(json.dumps(self.state["comments"]), json.dumps({**json.loads(before), "item-6": [dict(id="6", created_at="1", comment_html="Given to: mcp:desc-lead")]}))

    def test_forwarding_requires_the_valid_answer_at_its_recipient(self):
        script = runpy.run_path(str(SCRIPT))
        forwarded_match = script["forwarded_match"]
        apply_delivered = script["apply_delivered"]
        thread_aliases = script["thread_aliases"]
        card, newer = "a" * 32, "b" * 32
        text = "Decision example: yes."
        valid = ("2", {"text": text, "release": True})
        unreleased = ("2", {"text": text, "release": False})
        legacy_dismissed = ("2", {"answered": True, "choice": "dismissed", "text": "Decision example: dismissed."})
        self.assertEqual(thread_aliases("mcp:lead"), {"mcp:lead", "lead"})
        self.assertEqual(thread_aliases("lead"), {"mcp:lead", "lead"})
        self.assertFalse(forwarded_match(valid, "mcp:coord", [("1", "mcp:coord", text), ("3", "other", text), ("3", "coord", "Decision example: no.")]))
        self.assertFalse(forwarded_match(unreleased, "mcp:coord", [("3", "coord", text)]))
        self.assertFalse(forwarded_match(legacy_dismissed, "mcp:coord", [("3", "coord", "Decision example: dismissed.")]))
        self.assertTrue(forwarded_match(valid, "mcp:coord", [("3", "coord", "From Coordinator:\n" + text)]))
        self.assertTrue(forwarded_match(valid, "", [("3", None, text)]))
        rows = [
            {"card": card[:8], "handoff": "Waits for: answer, until card " + card, "lead": ""},
            {"card": card, "handoff": "", "lead": ""},
            {"card": card[:8], "handoff": "Waits for: answer, until card " + newer, "lead": ""},
            {"card": "", "handoff": "Waits for: answer, until card " + card, "lead": ""},
            {"card": "", "handoff": "Waits for: answer, until card " + newer, "lead": ""},
        ]
        released = apply_delivered(rows, {card})
        self.assertEqual([r.get("owner_released") for r in released[:3]], [card[:8], card, card[:8]])
        self.assertEqual(
            [r["handoff"] for r in released],
            ["", "", "Waits for: answer, until card " + newer, "", "Waits for: answer, until card " + newer],
        )

    def test_lead_dependency_on_another_board(self):
        self.state["comments"]["item-1"] = [{"id":"1", "created_at":"1", "comment_html":"Waits for: build, until OTH-12"}]
        for state in ("s-prog","s-done"):
            self.state["other_state"] = state
            r = self.run_script("list", "WORK", "--state", "Todo", "--json", "--leads")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(r.stdout)[0].get("dependency_done", False), state == "s-done")

    def test_handoffs_read_only_changed_open_items(self):
        self.state["states"] = [*STATES, {"id": "s-back", "name": "Backlog", "group": "backlog"}]
        self.state["items"] = items(6)
        for n, row in enumerate(self.state["items"]):
            row.update(updated_at="2026-01-01", description_html="<p>Said: t3:thread/request</p>")
        self.state["items"][0]["state"] = "s-done"
        self.state["items"][1].update(state="s-back", description_html="<p>Said: off-t3: meeting</p>")
        self.state["items"][5]["description_html"] = "<div><p>Test failure</p><p>Request: none</p></div>"
        self.state["items"][3]["state"] = "s-prog"
        self.state["items"][2]["description_html"] = "<p>Said: t3:thread/message:provider:reply</p>"
        self.state["items"][3]["description_html"] = "<p>Michael, 1 January: &quot;please compare&quot;</p>"
        self.state["comments"]["item-5"] = [{"id": "1", "created_at": "1", "comment_html": "<p>Given to: first</p>"}]

        def scan(previous):
            r = inproc.run(SCRIPT, "list", "WORK", "--handoffs", input=json.dumps(previous), env=self.env())
            self.assertEqual(r.returncode, 0, r.stderr)
            return {row["key"]: row for row in json.loads(r.stdout)}

        first = scan({})
        self.assertEqual([r["request"] for r in first.values()], [True, True, True, True, False])
        self.assertEqual(first["WORK-5"]["handoff"], "Given to: first")
        self.state["requests"].clear()
        self.state["items"][4]["updated_at"] = "2026-01-02"
        self.state["comments"]["item-5"].append({"id": "2", "created_at": "2", "comment_html": "<p>Waits for: report, until 2026-01-03</p>"})
        second = scan(first)
        self.assertEqual(first["WORK-5"]["words"], second["WORK-5"]["words"])
        self.assertEqual(second["WORK-5"]["handoff"], "Waits for: report, until 2026-01-03")
        self.assertEqual(second["WORK-5"]["lead"], "first")
        self.assertEqual(second["WORK-5"]["wake_id"], "2")
        self.assertEqual(second["WORK-4"], first["WORK-4"])
        self.assertEqual([url for _, url in self.state["requests"] if "/comments/" in url], [BASE + PROJECT + "/issues/item-5/comments/"])
        self.assertNotIn("please compare", self.log.read_text())

    def test_comments_since_gives_changed_items_whole_and_keeps_what_did_not_change(self):
        self.state["items"] = items(3)
        for row, day in zip(self.state["items"], ("2026-01-01", "2026-01-05", "2026-01-06")):
            row.update(state="s-done", updated_at=day + "T01:00:00Z", description_html="<p>Given to: early</p>")
        self.state["comments"]["item-2"] = [{"id": "c1", "created_at": "2026-01-05T01:00:00Z", "comment_html": "<p>Given to: chat-1</p>"}]

        def read():
            self.state["requests"].clear()
            r = self.run_script("list", "WORK", "--comments-since", "2026-01-05")
            self.assertEqual(r.returncode, 0, r.stderr)
            return json.loads(r.stdout), [url for _, url in self.state["requests"] if "/comments/" in url]

        rows, asked = read()
        self.assertEqual([r["key"] for r in rows], ["WORK-2", "WORK-3"], "done items count, older ones do not")
        shown = json.loads(self.run_script("show", "WORK-2").stdout)
        self.assertEqual((rows[0]["text"], rows[0]["comments"]), (shown["text"], shown["comments"]))
        self.assertEqual(len(asked), 2)
        self.assertEqual(read(), (rows, []), "nothing changed, so no comment is read again")
        self.state["items"][1]["updated_at"] = "2026-01-07T01:00:00Z"
        self.state["comments"]["item-2"].append({"id": "c2", "created_at": "2026-01-07T01:00:00Z", "comment_html": "<p>Given to: chat-2</p>"})
        rows, asked = read()
        self.assertEqual((len(rows[0]["comments"]), len(asked)), (2, 1))
        self.assertEqual(self.run_script("list", "WORK", "--comments-since", "5 January").returncode, 2)

    def test_snapshot_reads_open_item_descriptions_in_one_pass_without_comments(self):
        self.state["items"] = items(3)
        self.state["items"][0].update(state="s-done", updated_at="2026-01-01", description_html="<p>Finished when: done work</p>")
        self.state["items"][1].update(state="s-prog", updated_at="2026-01-01", description_html="<p>Finished when: open one</p>")
        self.state["items"][2].update(state="s-todo", updated_at="2026-01-01", description_html="<p>Finished when: open two</p>")
        self.state["comments"]["item-2"] = [{"id": "c1", "created_at": "2026-01-01T01:00:00Z", "comment_html": "<p>secret comment</p>"}]
        self.state["comments"]["item-3"] = [{"id": "c2", "created_at": "2026-01-01T02:00:00Z", "comment_html": "<p>another comment</p>"}]

        self.state["requests"].clear()
        r = inproc.run(SCRIPT, "list", "WORK", "--snapshot", env=self.env())
        self.assertEqual(r.returncode, 0, r.stderr)
        rows = {row["key"]: row for row in json.loads(r.stdout)}
        self.assertEqual(rows["WORK-1"]["text"], "Finished when: done work")
        self.assertEqual(rows["WORK-2"]["text"], "Finished when: open one")
        self.assertEqual(rows["WORK-3"]["text"], "Finished when: open two")
        self.assertNotIn("comments", rows["WORK-1"])
        self.assertNotIn("comments", rows["WORK-2"])
        self.assertNotIn("comments", rows["WORK-3"])
        self.assertEqual([url for _, url in self.state["requests"] if "/comments/" in url], [])

    def test_list_returns_items_with_labels_dates_priority_state_filter_and_never_logs_titles(self):
        self.state["items"][0].update(priority="urgent", target_date="2026-12-27", labels=["lb-hard"], created_at="2026-12-24T01:00:00Z", updated_at="2026-12-25T02:00:00Z")
        self.state["items"][1].update(state="s-prog", start_date="2026-12-30", labels=["lb-ops"])
        self.state["items"][4].update(state="s-todo", priority="medium", created_at="2026-12-23T01:00:00Z", description_html="<p>Waits for Michael: a yes to the public report.</p><p>More text.</p>")
        all_r = self.run_script("list", "work", "--json")
        self.assertEqual(all_r.returncode, 0, all_r.stderr)
        rows = json.loads(all_r.stdout)
        self.assertEqual([r["key"] for r in rows], ["WORK-1", "WORK-2", "WORK-3", "WORK-4", "WORK-5"])
        self.assertEqual(rows[0], {
            "key": "WORK-1", "title": "secret item title 1", "state": "Todo", "group": "unstarted",
            "priority": "urgent", "target_date": "2026-12-27", "start_date": None, "labels": ["hard-build"],
            "waits_for_owner": False,
            "created_at": "2026-12-24T01:00:00Z", "updated_at": "2026-12-25T02:00:00Z",
        })
        self.assertIs(rows[4]["waits_for_owner"], True)
        self.assertEqual((rows[1]["state"], rows[1]["start_date"], rows[1]["labels"]), ("In Progress", "2026-12-30", ["ops"]))
        # Case-insensitive --state filter returns full item fields across pages and logs result count without titles.
        todo_r = self.run_script("list", "WORK", "--state", "todo", "--json")
        self.assertEqual(todo_r.returncode, 0, todo_r.stderr)
        todo_rows = json.loads(todo_r.stdout)
        self.assertEqual([r["key"] for r in todo_rows], ["WORK-1", "WORK-3", "WORK-4", "WORK-5"])
        self.assertEqual(todo_rows[0], rows[0])
        # Plain text output without --json.
        plain = self.run_script("list", "WORK", "--state", "In Progress")
        self.assertEqual((plain.returncode, plain.stdout.strip()), (0, "WORK-2 [In Progress] secret item title 2"))
        # Unknown state and bad project fail closed.
        self.assertEqual(self.run_script("list", "WORK", "--state", "Nope", "--json").returncode, 1)
        self.assertEqual(self.run_script("list", "NOPE", "--json").returncode, 1)
        self.assertEqual(self.run_script("list", "WORK-1", "--json").returncode, 2)
        self.assertEqual(self.run_script("list", "WORK", "--state", " ", "--json").returncode, 2)
        # Log records unique action_id, command, outcome, format (on success and failure), count, and keys without titles.
        list_rows = [r for r in self.rows() if r["command"] == "list"]
        listed_rows = [r for r in list_rows if r["outcome"] == "listed"]
        failed_list = [r for r in list_rows if r["outcome"] == "failed"]
        self.assertEqual(len(listed_rows), 3)
        self.assertEqual(len({r["action_id"] for r in list_rows}), len(list_rows))
        self.assertTrue(all(r["format"] == "json" for r in failed_list))
        self.assertEqual((listed_rows[1]["item"], listed_rows[1]["state"], listed_rows[1]["format"], listed_rows[1]["count"], listed_rows[1]["keys"]),
                         ("WORK", "todo", "json", 4, ["WORK-1", "WORK-3", "WORK-4", "WORK-5"]))
        self.assertEqual((listed_rows[2]["format"], listed_rows[2]["count"], listed_rows[2]["keys"]), ("text", 1, ["WORK-2"]))
        self.assertNotIn("secret item title", self.log.read_text())

    def test_the_record_survives_the_terminal_per_log_probe(self):
        env = {k: v for k, v in self.env().items() if k != "PLANE_ITEM_LOG"}
        done = subprocess.run([sys.executable, str(LOG_PROBE), "--expect", '"script": "plane-item".*"outcome": "moved"', "--env", "PLANE_BASE_URL=" + env["PLANE_BASE_URL"],
                               "--env", "PLANE_API_KEY=" + KEY, "--", sys.executable, "-I", str(SCRIPT), "transition", "WORK-4", "--state", "In Progress"],
                              capture_output=True, text=True, timeout=120, env=dict(env, XDG_STATE_HOME=str(Path(self.tmp.name) / "probe-state")))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("PASS", done.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
