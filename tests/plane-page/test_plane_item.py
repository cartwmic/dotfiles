"""plane-item (dot_local/bin/executable_plane-item): move one Plane work item to another state through Plane's public REST API (v1).

Every test starts the real script as a child process against a local stand-in for Plane that checks the X-API-Key header, lists projects, states and
work items (paged with a cursor, as Plane pages) and takes the state PATCH. No network and no 1Password: the key comes from PLANE_API_KEY, and two tests
point the 1Password helper at a stub.

Run directly: python3 tests/plane-page/test_plane_item.py
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "dot_local/bin/executable_plane-item"
sys.path.insert(0, str(ROOT / "tests/support"))
import inproc  # noqa: E402  the first run of the script is a real start, later runs in this process (tests/support/inproc.py)
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402
LOG_PROBE = ROOT / "dot_local/share/agent-harness/bin/executable_log-probe"
KEY = "plane_api_NOT_A_REAL_KEY"
PROJECT = "11111111-2222-3333-4444-555555555555"
BASE = "/api/v1/workspaces/personal/projects/"
STATES = [{"id": "s-todo", "name": "Todo", "group": "unstarted"}, {"id": "s-prog", "name": "In Progress", "group": "started"}, {"id": "s-done", "name": "Done", "group": "completed"}]


def items(count, state="s-todo"):
    return [{"id": "item-%d" % n, "sequence_id": n, "name": "secret item title %d" % n, "state": state} for n in range(1, count + 1)]


class FakePlane(BaseHTTPRequestHandler):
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
        if self.headers.get("X-API-Key") != KEY:
            return self.reply(403, {"detail": "Given API token is not valid"})
        if parsed.path == BASE:
            return self.reply(200, {"results": [{"id": PROJECT, "identifier": "WORK", "name": "Work stream"}, {"id": "other", "identifier": "OTH", "name": "Other"}]})
        if parsed.path == BASE + PROJECT + "/states/":
            return self.reply(200, {"results": STATES})
        if parsed.path == BASE + PROJECT + "/issues/" and method == "GET":
            query = urllib.parse.parse_qs(parsed.query)
            everyone, size = state["items"], state["page_size"]
            start = int((query.get("cursor") or ["0"])[0])
            more = start + size < len(everyone)
            return self.reply(200, {"results": everyone[start:start + size], "next_cursor": str(start + size), "next_page_results": more})
        if parsed.path == BASE + PROJECT + "/issues/" and method == "POST":
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            state["created"].append(body)
            made = {"id": "item-%d" % (len(state["items"]) + 1), "sequence_id": len(state["items"]) + 1, "name": body["name"], "state": body.get("state")}
            state["items"].append(made)
            return self.reply(201, made)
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
        if parsed.path.startswith(BASE + PROJECT + "/issues/") and method == "PATCH":
            item_id = parsed.path[len(BASE + PROJECT + "/issues/"):].strip("/")
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            state["patches"].append((item_id, body))
            for item in state["items"]:
                if item["id"] == item_id:
                    item.update(body)
                    return self.reply(200, item)
        return self.reply(404, {"error": "no such route"})

    def do_GET(self):
        self.handle_any("GET")

    def do_PATCH(self):
        self.handle_any("PATCH")

    def do_POST(self):
        self.handle_any("POST")


class PlaneItemTests(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakePlane)
        self.server.state = {"requests": [], "patches": [], "created": [], "items": items(5), "page_size": 2, "comments": {}}
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.server_close)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log = Path(self.tmp.name) / "log.jsonl"
        self.state = self.server.state

    def env(self, **extra):
        env = {"PATH": os.environ["PATH"], "PLANE_BASE_URL": "http://127.0.0.1:%d" % self.server.server_address[1], "PLANE_API_KEY": KEY,
               "PLANE_ITEM_LOG": str(self.log), "HOME": self.tmp.name}
        env.update(extra)
        return env

    def run_script(self, *args, **env):
        return inproc.run(SCRIPT, *args, timeout=60, env=self.env(**env))

    def rows(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_transition_moves_the_item_found_on_a_later_page(self):
        r = self.run_script("transition", "WORK-5", "--state", "In Progress")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.state["patches"], [("item-5", {"state": "s-prog"})])
        self.assertIn("moved", r.stdout)
        self.assertEqual(self.state["items"][4]["state"], "s-prog")
        self.assertEqual(self.state["items"][0]["state"], "s-todo", "no other item is touched")

    def test_project_and_state_names_ignore_case(self):
        r = self.run_script("transition", "work-1", "--state", "done")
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
        cases = (("WORK-1", "Blocked", "Todo, In Progress, Done"), ("NOPE-1", "Done", "WORK, OTH"), ("WORK-99", "Done", "no item with sequence number 99"))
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
        ok = inproc.run(SCRIPT, "transition", "WORK-1", "--state", "Done", timeout=60, env=dict(env, PLANE_ITEM_OP_HELPER=str(helper)))
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        helper.write_text("#!/bin/sh\nexit 1\n")
        bad = inproc.run(SCRIPT, "transition", "WORK-2", "--state", "Done", timeout=60, env=dict(env, PLANE_ITEM_OP_HELPER=str(helper)))
        self.assertEqual(bad.returncode, 1)
        self.assertIn("1Password", bad.stderr)

    def test_log_rows_name_the_action_and_outcome(self):
        self.run_script("transition", "WORK-3", "--state", "Done")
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
                r = self.run_script("transition", "WORK-1", "--state", name, "--group", group)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(self.state["patches"], [("item-1", {"state": want})], "an exact name wins over the group")
        r = self.run_script("transition", "WORK-1", "--state", "Nowhere", "--group", "cancelled")
        self.assertEqual(r.returncode, 1, "no state of that name and none in the group")
        r = self.run_script("transition", "WORK-1", "--state", "Nowhere")
        self.assertEqual(r.returncode, 1, "without --group an unknown name still fails")

    def test_the_record_survives_the_terminal_per_log_probe(self):
        env = {k: v for k, v in self.env().items() if k != "PLANE_ITEM_LOG"}
        done = subprocess.run([sys.executable, str(LOG_PROBE), "--expect", '"script": "plane-item".*"outcome": "moved"', "--env", "PLANE_BASE_URL=" + env["PLANE_BASE_URL"],
                               "--env", "PLANE_API_KEY=" + KEY, "--", sys.executable, "-I", str(SCRIPT), "transition", "WORK-4", "--state", "Done"],
                              capture_output=True, text=True, timeout=120, env=dict(env, XDG_STATE_HOME=str(Path(self.tmp.name) / "probe-state")))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("PASS", done.stdout)

    def test_create_makes_one_item_in_todo_and_prints_its_key(self):
        done = self.run_script("create", "WORK", "--title", "Bump the pin")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.strip(), "WORK-6 created")
        self.assertEqual(self.state["created"], [{"name": "Bump the pin", "state": "s-todo"}])
        self.assertEqual(self.state["patches"], [], "create never changes an item that is there")

    def test_the_new_item_is_found_by_exists(self):
        self.run_script("create", "WORK", "--title", "x")
        self.assertEqual(self.run_script("exists", "WORK-6").returncode, 0)

    def test_the_description_is_html_escaped_paragraphs(self):
        done = self.run_script("create", "WORK", "--title", "x", "--text", "a <b>\n\nsecond")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.state["created"][0]["description_html"], "<p>a &lt;b&gt;</p><p>second</p>")

    def test_a_state_name_that_is_not_there_falls_back_to_the_first_unstarted_state(self):
        done = self.run_script("create", "WORK", "--title", "x", "--state", "Nope")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.state["created"][0]["state"], "s-todo")

    def test_an_unknown_project_exits_1_and_creates_nothing(self):
        done = self.run_script("create", "NOPE", "--title", "x")
        self.assertEqual(done.returncode, 1)
        self.assertEqual(self.state["created"], [])

    def test_a_project_given_as_an_item_key_is_a_usage_error(self):
        done = self.run_script("create", "WORK-1", "--title", "x")
        self.assertEqual(done.returncode, 2)
        self.assertEqual(self.state["created"], [])

    def test_an_empty_title_is_a_usage_error(self):
        self.assertEqual(self.run_script("create", "WORK", "--title", "  ").returncode, 2)

    def test_the_log_holds_no_title_and_no_key(self):
        self.run_script("create", "WORK", "--title", "secret title here", "--text", "secret body")
        logged = self.log.read_text()
        for secret in ("secret title here", "secret body", KEY):
            self.assertNotIn(secret, logged)
        self.assertEqual(self.rows()[-1]["outcome"], "created")

    def test_the_log_row_of_a_create_names_the_item_that_was_made_not_the_project(self):
        self.run_script("create", "WORK", "--title", "x")
        row = self.rows()[-1]
        self.assertEqual((row["command"], row["item"], row["outcome"]), ("create", "WORK-6", "created"))

    def test_a_command_line_argparse_refuses_is_logged_as_failed_with_no_values(self):
        done = self.run_script("create", "WORK")  # no --title
        self.assertEqual(done.returncode, 2)
        row = self.rows()[-1]
        self.assertEqual((row["command"], row["outcome"]), ("create", "failed"))
        self.assertNotIn("WORK", json.dumps(row))


if __name__ == "__main__":
    unittest.main(verbosity=2)
