"""plane-page (dot_local/bin/executable_plane-page): Pages in the personal Plane through the web app's session API.

Every test starts the real script as a child process against a local stand-in for Plane that behaves like the web API: a CSRF token endpoint, a form
sign-in that sets a session cookie or redirects with an error, session-only reads, writes that also need the X-CSRFToken header, and a project list.
No network and no 1Password: credentials come from the script's test environment variables, and one test points the 1Password helper at a stub.

Run directly: python3 tests/plane-page/test_plane_page.py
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

SCRIPT = Path(__file__).resolve().parents[2] / "dot_local/bin/executable_plane-page"
PROJECT_ID = "11111111-2222-3333-4444-555555555555"
EMAIL, PASSWORD, CSRF, SESSION = "me@example.test", "correct horse", "csrf-token-1", "session-1"


class FakePlane(BaseHTTPRequestHandler):
    """State lives on the server object: requests (method, path), pages, and whether the sign-in is refused."""

    def log_message(self, *args):
        pass

    def reply(self, code, body=None, headers=None):
        raw = json.dumps(body).encode() if body is not None else b""
        self.send_response(code)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def cookies(self):
        return dict(c.strip().split("=", 1) for c in self.headers.get("Cookie", "").split(";") if "=" in c)

    def read(self):
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def handle_any(self, method):
        state = self.server.state
        state["requests"].append((method, self.path))
        path = self.path
        if path == "/auth/get-csrf-token/":
            return self.reply(200, {"csrf_token": CSRF}, {"Set-Cookie": "csrftoken=%s; Path=/" % CSRF})
        if path == "/auth/sign-in/" and method == "POST":
            form = urllib.parse.parse_qs(self.read().decode())
            good = (form.get("csrfmiddlewaretoken") == [CSRF] and self.cookies().get("csrftoken") == CSRF
                    and form.get("email") == [EMAIL] and form.get("password") == [PASSWORD] and not state["refuse_sign_in"])
            if not good:
                return self.reply(302, headers={"Location": "/?error_code=5000&error_message=REQUIRED_EMAIL_PASSWORD_SIGN_IN"})
            return self.reply(302, headers={"Location": "/?next_path=%2F", "Set-Cookie": "session-id=%s; Path=/" % SESSION})
        if self.cookies().get("session-id") != SESSION:
            return self.reply(401, {"error": "Authentication credentials were not provided."})
        if method != "GET" and self.headers.get("X-CSRFToken") != CSRF:
            return self.reply(403, {"detail": "CSRF Failed"})
        if path == "/api/users/me/":
            return self.reply(200, {"id": "u1"})
        if state["break_pages"] and "/pages/" in path:
            return self.reply(500, {"error": "boom"})
        base = "/api/workspaces/personal/projects/"
        if path == base:
            return self.reply(200, [{"id": PROJECT_ID, "identifier": "WORK", "name": "Work stream"}, {"id": "other", "identifier": "OTH", "name": "Other"}])
        pages = state["pages"]
        prefix = base + PROJECT_ID + "/pages/"
        if path == prefix and method == "GET":
            return self.reply(200, {"results": list(pages.values())} if state.get("wrap_pages") else list(pages.values()))
        if path == prefix and method == "POST":
            body = json.loads(self.read())
            page = {"id": "page-%d" % (len(pages) + 1), "name": body["name"], "description_html": body["description_html"], "access": body["access"], "updated_at": "2026-12-03T01:02:03Z"}
            pages[page["id"]] = page
            return self.reply(201, page)
        if path.startswith(prefix) and path.endswith("/"):
            page_id = path[len(prefix):-1]
            if page_id not in pages:
                return self.reply(404, {"error": "Page not found"})
            if method == "GET":
                return self.reply(200, pages[page_id])
            if method == "PATCH":
                pages[page_id].update(json.loads(self.read()))
                return self.reply(200, pages[page_id])
        return self.reply(404, {"error": "no such route"})

    def do_GET(self):
        self.handle_any("GET")

    def do_POST(self):
        self.handle_any("POST")

    def do_PATCH(self):
        self.handle_any("PATCH")


class PlanePageTests(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakePlane)
        self.server.state = {"requests": [], "pages": {}, "refuse_sign_in": False, "break_pages": False}
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.server_close)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log = Path(self.tmp.name) / "log.jsonl"

    def env(self, **extra):
        env = {"PATH": os.environ["PATH"], "PLANE_BASE_URL": "http://127.0.0.1:%d" % self.server.server_address[1], "PLANE_PAGE_EMAIL": EMAIL,
               "PLANE_PAGE_PASSWORD": PASSWORD, "PLANE_PAGE_LOG": str(self.log), "HOME": self.tmp.name}
        env.update(extra)
        return env

    def run_script(self, *args, **env):
        return subprocess.run([sys.executable, "-I", str(SCRIPT), *args], capture_output=True, text=True, timeout=60, env=self.env(**env))

    def write(self, name, text):
        path = Path(self.tmp.name) / name
        path.write_text(text)
        return str(path)

    def log_lines(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def test_create_signs_in_with_csrf_and_session_then_the_page_reads_back(self):
        md = self.write("a.md", "# Plan\n\nSome **bold** text with `code`.\n\n- one\n- two\n")
        made = self.run_script("create", "--project", "WORK", "--name", "My plan", "--file", md, "--json")
        self.assertEqual(made.returncode, 0, made.stderr)
        page = json.loads(made.stdout)
        self.assertEqual(page["name"], "My plan")
        self.assertEqual(page["description_html"], "<h1>Plan</h1><p>Some <strong>bold</strong> text with <code>code</code>.</p><ul><li><p>one</p></li><li><p>two</p></li></ul>")
        got = self.run_script("get", "--project", "WORK", page["id"], "--json")
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertEqual(json.loads(got.stdout), page)
        # the sign-in came before every other call: CSRF token first, then the form, then the session check
        first = [r for r in self.server.state["requests"][:3]]
        self.assertEqual(first, [("GET", "/auth/get-csrf-token/"), ("POST", "/auth/sign-in/"), ("GET", "/api/users/me/")])

    def test_html_file_is_sent_as_it_is_and_update_changes_the_body_and_name(self):
        made = json.loads(self.run_script("create", "--project", "WORK", "--name", "P", "--file", self.write("a.html", "<p>one</p>"), "--json").stdout)
        self.assertEqual(made["description_html"], "<p>one</p>")
        done = self.run_script("update", "--project", PROJECT_ID, made["id"], "--file", self.write("b.html", "<p>two</p>"), "--name", "P2")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.server.state["pages"][made["id"]]["description_html"], "<p>two</p>")
        self.assertEqual(self.server.state["pages"][made["id"]]["name"], "P2")
        self.assertNotIn(("GET", "/api/workspaces/personal/projects/"), self.server.state["requests"][4:], "a project id needs no lookup")

    def test_text_output_of_create_and_update_ends_with_the_page_link(self):
        made = self.run_script("create", "--project", "WORK", "--name", "Linked", "--file", self.write("a.md", "x"))
        link = "%s/personal/projects/%s/pages/page-1/" % (self.env()["PLANE_BASE_URL"], PROJECT_ID)
        self.assertEqual(made.stdout.splitlines(), ["created Linked", link])
        changed = self.run_script("update", "--project", "WORK", "page-1", "--name", "Renamed")
        self.assertEqual(changed.stdout.splitlines(), ["updated Renamed", link])

    def test_markdown_the_converter_once_looped_on_still_finishes_with_the_right_html(self):
        cases = (("```python title=x\nprint(1)\n```\n", '<pre><code class="language-python">print(1)</code></pre>'),
                 ("```c#\nx < y\n```", '<pre><code class="language-c#">x &lt; y</code></pre>'),
                 ("| a | b |\nplain text\n", "<p>| a | b | plain text</p>"),
                 ("|just a pipe", "<p>|just a pipe</p>"))
        for text, want in cases:
            with self.subTest(text=text):
                done = subprocess.run([sys.executable, "-I", str(SCRIPT), "create", "--project", "WORK", "--name", "m", "--file", self.write("m.md", text), "--json"],
                                      capture_output=True, text=True, timeout=20, env=self.env())
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(json.loads(done.stdout)["description_html"], want)

    def test_list_prints_one_line_per_page_and_json_prints_plane_s_answer(self):
        self.run_script("create", "--project", "WORK", "--name", "First", "--file", self.write("a.md", "x"))
        self.run_script("create", "--project", "WORK", "--name", "Second", "--file", self.write("b.md", "y"))
        text = self.run_script("list", "--project", "WORK")
        self.assertEqual(text.returncode, 0, text.stderr)
        self.assertEqual([line.split("  ")[-1] for line in text.stdout.splitlines()], ["First", "Second"])
        data = json.loads(self.run_script("list", "--project", "WORK", "--json").stdout)
        self.assertEqual([p["name"] for p in data], ["First", "Second"])

    def test_project_resolves_by_identifier_without_case_and_by_name_and_refuses_an_unknown_one(self):
        for ref in ("work", "WORK", "Work stream"):
            self.assertEqual(self.run_script("list", "--project", ref).returncode, 0, ref)
        before = len(self.server.state["requests"])
        bad = self.run_script("list", "--project", "NOPE")
        self.assertEqual(bad.returncode, 1)
        self.assertIn("no project matches 'NOPE'", bad.stderr)
        self.assertIn("WORK (Work stream)", bad.stderr)
        self.assertFalse([r for r in self.server.state["requests"][before:] if "/pages/" in r[1]], "an unknown project reaches no page route")

    def test_wrong_password_fails_closed_and_touches_no_page(self):
        self.server.state["refuse_sign_in"] = True
        done = self.run_script("list", "--project", "WORK")
        self.assertEqual(done.returncode, 1)
        self.assertIn("sign-in refused (5000)", done.stderr)
        self.assertEqual([r for r in self.server.state["requests"] if r[1].startswith("/api/")], [])
        self.assertNotIn(PASSWORD, done.stderr + done.stdout)

    def test_a_server_error_and_a_missing_page_exit_1_with_the_status(self):
        missing = self.run_script("get", "--project", "WORK", "nope")
        self.assertEqual(missing.returncode, 1)
        self.assertIn("answered 404", missing.stderr)
        self.server.state["break_pages"] = True
        broken = self.run_script("list", "--project", "WORK")
        self.assertEqual(broken.returncode, 1)
        self.assertIn("answered 500", broken.stderr)

    def test_an_unreachable_plane_exits_1(self):
        done = self.run_script("list", "--project", "WORK", PLANE_BASE_URL="http://127.0.0.1:9")
        self.assertEqual(done.returncode, 1)
        self.assertIn("could not be reached", done.stderr)

    def test_a_missing_file_or_an_empty_update_exits_2_before_any_request(self):
        no_file = self.run_script("create", "--project", "WORK", "--name", "x", "--file", "/nonexistent.md")
        empty = self.run_script("update", "--project", "WORK", "page-1")
        self.assertEqual((no_file.returncode, empty.returncode), (2, 2))
        self.assertEqual(self.server.state["requests"], [])

    def test_credentials_come_from_the_one_password_helper_when_not_in_the_environment(self):
        helper = self.write("helper.sh", '#!/bin/sh\ncase "$1" in\n  op://developer/plane/email) printf "%s" "$PLANE_STUB_EMAIL";;\n  op://developer/plane/password) printf "%s" "$PLANE_STUB_PASSWORD";;\n  *) exit 1;;\nesac\n')
        os.chmod(helper, 0o755)
        env = {"PLANE_PAGE_OP_HELPER": helper, "PLANE_STUB_EMAIL": EMAIL, "PLANE_STUB_PASSWORD": PASSWORD}
        no_creds = {k: v for k, v in self.env(**env).items() if k not in ("PLANE_PAGE_EMAIL", "PLANE_PAGE_PASSWORD")}
        done = subprocess.run([sys.executable, "-I", str(SCRIPT), "list", "--project", "WORK"], capture_output=True, text=True, timeout=60, env=no_creds)
        self.assertEqual(done.returncode, 0, done.stderr)
        broken = dict(no_creds, PLANE_PAGE_OP_HELPER="/nonexistent-helper")
        done = subprocess.run([sys.executable, "-I", str(SCRIPT), "list", "--project", "WORK"], capture_output=True, text=True, timeout=60, env=broken)
        self.assertEqual(done.returncode, 1)
        self.assertIn("1Password", done.stderr)

    def test_each_run_logs_one_line_that_holds_no_secret_or_body(self):
        md = self.write("a.md", "secret body text")
        self.run_script("create", "--project", "WORK", "--name", "Logged", "--file", md)
        self.server.state["refuse_sign_in"] = True
        self.run_script("list", "--project", "WORK")
        lines = self.log_lines()
        self.assertEqual([(l["command"], l["ok"]) for l in lines], [("create", True), ("list", False)])
        self.assertEqual(lines[0]["page_id"], "page-1")
        self.assertIn("sign-in refused", lines[1]["error"])
        raw = self.log.read_text()
        for secret in (PASSWORD, EMAIL, SESSION, CSRF, "secret body text"):
            self.assertNotIn(secret, raw)

    def test_a_page_id_that_is_not_a_plain_id_is_refused_before_any_request_and_logged(self):
        for bad in ("../projects", "My Plan", "a/b", "..", "x\ty", "a?b=1", "a#b", "x" * 65):
            for command in ("get", "update"):
                with self.subTest(page_id=bad, command=command):
                    self.server.state["requests"].clear()
                    self.log.unlink(missing_ok=True)
                    extra = ["--name", "n"] if command == "update" else []
                    done = self.run_script(command, "--project", "WORK", bad, *extra)
                    self.assertEqual(done.returncode, 2, done.stderr)
                    self.assertIn("page id must be", done.stderr)
                    self.assertNotIn("Traceback", done.stderr)
                    self.assertEqual(self.server.state["requests"], [], "no sign-in and no path traversal")
                    rows = self.log_lines()
                    self.assertEqual([(r["command"], r["ok"], r["page_id"]) for r in rows], [(command, False, bad)])
                    self.assertIn("page id must be", rows[0]["error"])

    def test_a_workspace_slug_and_project_id_cannot_add_path_segments(self):
        done = self.run_script("list", "--project", PROJECT_ID, PLANE_WORKSPACE_SLUG="personal/../x?y#z")
        self.assertEqual(done.returncode, 1)
        paths = [r[1] for r in self.server.state["requests"] if r[1].startswith("/api/workspaces")]
        self.assertEqual(paths, ["/api/workspaces/personal%2F..%2Fx%3Fy%23z/projects/" + PROJECT_ID + "/pages/"])

    def test_a_malformed_base_url_exits_1_cleanly_and_is_logged(self):
        done = self.run_script("list", "--project", "WORK", PLANE_BASE_URL="http://127.0.0.1:notaport")
        self.assertEqual(done.returncode, 1)
        self.assertNotIn("Traceback", done.stderr)
        self.assertIn("could not be reached", done.stderr)
        rows = self.log_lines()
        self.assertEqual([(r["command"], r["ok"]) for r in rows], [("list", False)])

    def test_the_log_keeps_the_http_status_but_not_the_body_plane_sent_back(self):
        self.server.state["break_pages"] = True
        done = self.run_script("list", "--project", "WORK")
        self.assertEqual(done.returncode, 1)
        self.assertIn("boom", done.stderr)
        rows = self.log_lines()
        self.assertIn("answered 500", rows[0]["error"])
        self.assertNotIn("boom", self.log.read_text())

    def test_list_accepts_a_paged_answer_with_results(self):
        self.run_script("create", "--project", "WORK", "--name", "First", "--file", self.write("a.md", "x"))
        self.server.state["wrap_pages"] = True
        done = self.run_script("list", "--project", "WORK")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual([line.split("  ")[-1] for line in done.stdout.splitlines()], ["First"])

    # comment-sync record after a write (the write itself always stands)

    def stub_comment_sync(self, exit_code=0):
        stub = Path(self.tmp.name) / "comment-sync"
        calls = Path(self.tmp.name) / "record-calls.jsonl"
        stub.write_text("#!/usr/bin/env python3\nimport json, sys\nopen(%r, 'a').write(json.dumps({'argv': sys.argv[1:], 'stdin': sys.stdin.read()}) + '\\n')\nsys.exit(%d)\n" % (str(calls), exit_code))
        stub.chmod(0o755)
        return str(stub), calls

    def test_create_and_update_record_the_page_as_the_write_answered_it(self):
        stub, calls = self.stub_comment_sync()
        made = self.run_script("create", "--project", "WORK", "--name", "P", "--file", self.write("a.html", "<p>one</p>"), "--json", PLANE_PAGE_COMMENT_SYNC_BIN=stub)
        self.assertEqual(made.returncode, 0, made.stderr)
        page = json.loads(made.stdout)
        self.run_script("update", "--project", "WORK", page["id"], "--file", self.write("b.html", "<p>two</p>"), PLANE_PAGE_COMMENT_SYNC_BIN=stub)
        rows = [json.loads(line) for line in calls.read_text().splitlines()]
        self.assertEqual([r["argv"] for r in rows], [["record", "--plane-page", "WORK:" + page["id"], "--page-json", "-"]] * 2)
        self.assertEqual(json.loads(rows[0]["stdin"]), page)
        self.assertEqual(json.loads(rows[1]["stdin"])["description_html"], "<p>two</p>")

    def test_reads_do_not_record(self):
        stub, calls = self.stub_comment_sync()
        self.run_script("create", "--project", "WORK", "--name", "P", "--file", self.write("a.html", "<p>one</p>"), PLANE_PAGE_COMMENT_SYNC_BIN=stub)
        calls.unlink()
        self.run_script("get", "--project", "WORK", "page-1", PLANE_PAGE_COMMENT_SYNC_BIN=stub)
        self.run_script("list", "--project", "WORK", PLANE_PAGE_COMMENT_SYNC_BIN=stub)
        self.assertFalse(calls.exists())

    def test_a_failed_record_warns_and_the_write_still_stands(self):
        stub, _ = self.stub_comment_sync(exit_code=3)
        made = self.run_script("create", "--project", "WORK", "--name", "P", "--file", self.write("a.html", "<p>one</p>"), PLANE_PAGE_COMMENT_SYNC_BIN=stub)
        self.assertEqual(made.returncode, 0, made.stderr)
        self.assertIn("comment-sync record failed (exit 3)", made.stderr)
        self.assertIn("unread", made.stderr)
        self.assertEqual(len(self.server.state["pages"]), 1)

    def test_a_missing_comment_sync_warns_too(self):
        made = self.run_script("create", "--project", "WORK", "--name", "P", "--file", self.write("a.html", "<p>one</p>"), PLANE_PAGE_COMMENT_SYNC_BIN=str(Path(self.tmp.name) / "nope"))
        self.assertEqual(made.returncode, 0, made.stderr)
        self.assertIn("comment-sync record could not run", made.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
