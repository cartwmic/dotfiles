"""comment-sync (dot_local/bin/executable_comment-sync): the gate that refuses a write while comments are unread.

Every test starts the real script as a child process. GitHub is a stand-in `gh` (a small Python script that answers `gh api --paginate PATH` from a JSON file
the test writes) and shartifacts is a local HTTP server; no network. One test runs the script under the repo's log-probe to show the record survives the terminal.

Run directly: python3 tests/comment-sync/test_comment_sync.py
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "dot_local/bin/executable_comment-sync"
sys.path.insert(0, str(ROOT / "tests/support"))
import inproc  # noqa: E402  the first run of the script is a real start, later runs in this process (tests/support/inproc.py)
LOG_PROBE = ROOT / "dot_local/share/agent-harness/bin/executable_log-probe"
PR = "octo/repo#7"
SECRET_BODY = "please rename the flag before you merge, token-looking-text-ghp_NOTREAL"

FAKE_GH = """#!/usr/bin/env python3
import json, os, sys
data = json.load(open(os.environ["FAKE_GH_DATA"]))
if os.environ.get("FAKE_GH_FAIL"):
    sys.exit(4)
if os.environ.get("FAKE_GH_HANG"):
    import signal
    signal.pause()  # Only the comment checker's timeout should end this fake request.
if os.environ.get("FAKE_GH_STDERR"):
    sys.stderr.write(os.environ["FAKE_GH_STDERR"] + "\\n")
    sys.exit(1)
path = sys.argv[-1]
if os.environ.get("FAKE_GH_PAGES") and path in data:
    items = data[path]
    for i in range(0, len(items), 2):          # --paginate prints one array per page, back to back
        sys.stdout.write(json.dumps(items[i:i + 2]))
elif path in data:
    sys.stdout.write(json.dumps(data[path]))
else:
    sys.stderr.write("404 " + path)
    sys.exit(1)
"""


def gh_comment(cid, login="reviewer", body=SECRET_BODY):
    return {"id": cid, "user": {"login": login}, "created_at": "2026-12-03T01:02:03Z", "body": body}


class Shartifacts(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        comments = self.server.comments.get(self.path)
        raw = json.dumps(comments if comments is not None else {"error": "no such page"}).encode()
        status = 200 if comments is not None else 404
        page = self.path.split("/")[-2]
        if page == "down":
            status = 503  # a page whose service is down: a transient outage
        elif page == "limited":
            status = 429
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class CommentSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.state = self.dir / "state/comment-sync-state.json"
        self.log = self.dir / "log.jsonl"
        self.gh_data = self.dir / "gh.json"
        self.gh = self.dir / "gh"
        self.gh.write_text(FAKE_GH)
        self.gh.chmod(0o755)
        self.set_gh()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Shartifacts)
        self.server.comments = {}
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.server_close)

    def set_gh(self, issue=None, review=None):
        self.gh_data.write_text(json.dumps({"repos/octo/repo/issues/7/comments": issue or [], "repos/octo/repo/pulls/7/comments": review or []}))

    def env(self, **extra):
        env = {"PATH": os.environ["PATH"], "HOME": self.tmp.name, "COMMENT_SYNC_STATE_PATH": str(self.state), "COMMENT_SYNC_LOG": str(self.log),
               "COMMENT_SYNC_GH_BIN": str(self.gh), "FAKE_GH_DATA": str(self.gh_data),
               "COMMENT_SYNC_SHARTIFACTS_URL": "http://127.0.0.1:%d/api/artifacts" % self.server.server_address[1]}
        env.update(extra)
        return env

    def run_script(self, *args, **env):
        return inproc.run(SCRIPT, *args, timeout=60, env=self.env(**env))

    def log_rows(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    # GitHub

    def test_unread_comments_refuse_then_ack_then_clean(self):
        self.set_gh(issue=[gh_comment(11)], review=[gh_comment(12, "other")])
        refused = self.run_script("check", "--pr", PR)
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("2 unread", refused.stdout)
        self.assertIn("reviewer", refused.stdout)
        self.assertIn("other", refused.stdout)
        self.assertIn("please rename the flag", refused.stdout)
        self.assertEqual(json.loads(self.state.read_text()), {"pending:pr:" + PR: ["issue:11", "review:12"]}, "check alone marks nothing seen; it saves what it saw")
        self.assertEqual(self.run_script("ack", "--pr", PR).returncode, 0)
        self.assertEqual(self.run_script("check", "--pr", PR).returncode, 0)

    def test_from_lists_only_that_persons_comments_and_their_open_threads(self):
        def thread(cid, login, body="why this?", resolved=False):
            return {"isResolved": resolved, "comments": {"nodes": [{"databaseId": cid, "createdAt": "t", "body": body, "author": login and {"login": login}}]}}

        def answer(comments, threads):
            self.gh_data.write_text(json.dumps({
                "repos/octo/repo/issues/7/comments": comments, "repos/octo/repo/pulls/7/comments": [],
                "graphql": {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": threads, "pageInfo": {"hasNextPage": False}}}}}}}))

        others = [thread(20, "other"), thread(21, None), thread(22, "octo", resolved=True), thread(23, "octo", "done <!-- agent-comment -->")]
        answer([gh_comment(11), gh_comment(12, "octo[bot]"), gh_comment(13, "Octo", "agent <!-- agent-comment -->")], others)
        self.assertEqual(self.run_script("check", "--pr", PR, "--from", "octo").returncode, 0)
        answer([gh_comment(11), gh_comment(14, "Octo", "please wait")], others + [thread(24, "Octo")])
        refused = self.run_script("check", "--pr", PR, "--from", "octo")
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("issue:14", refused.stdout)
        self.assertIn("review:24", refused.stdout)
        self.assertEqual(self.log_rows()[-1]["unread_ids"], ["pr:%s:issue:14" % PR, "pr:%s:review:24" % PR])
        self.assertEqual(self.log_rows()[-1]["from"], "octo")
        self.run_script("ack", "--pr", PR)
        still = self.run_script("check", "--pr", PR, "--from", "octo")
        self.assertEqual(still.returncode, 1, "an open thread is resolved on GitHub, not acked")
        self.assertNotIn("issue:14", still.stdout)
        self.assertIn("issue:11", self.run_script("check", "--pr", PR).stdout, "without --from every person's comments count")
        self.assertIsNone(self.log_rows()[-1]["from"])
        answer([], [{"isResolved": False}])
        self.assertEqual(self.run_script("check", "--pr", PR, "--from", "octo").returncode, 3, "a thread it cannot read never passes")
        self.assertEqual(self.run_script("check", "--shartifact", "page", "--from", "octo").returncode, 2)

    def test_a_new_comment_after_ack_is_the_only_one_listed(self):
        self.set_gh(issue=[gh_comment(11, body="first one")])
        self.run_script("check", "--pr", PR)
        self.run_script("ack", "--pr", PR)
        self.set_gh(issue=[gh_comment(11, body="first one"), gh_comment(13, "late", body="second one")])
        again = self.run_script("check", "--pr", PR)
        self.assertEqual(again.returncode, 1)
        self.assertIn("1 unread", again.stdout)
        self.assertIn("second one", again.stdout)
        self.assertNotIn("first one", again.stdout)

    def test_conversation_and_review_comments_with_the_same_number_are_two_comments(self):
        self.set_gh(issue=[gh_comment(5, body="on the conversation")])
        self.run_script("check", "--pr", PR)
        self.run_script("ack", "--pr", PR)
        self.set_gh(issue=[gh_comment(5, body="on the conversation")], review=[gh_comment(5, body="inline on a line")])
        again = self.run_script("check", "--pr", PR)
        self.assertEqual(again.returncode, 1, again.stdout)
        self.assertIn("inline on a line", again.stdout)

    def test_paginated_gh_output_is_read_whole(self):
        self.set_gh(issue=[gh_comment(i, body="c%d" % i) for i in range(1, 6)])
        refused = self.run_script("check", "--pr", PR, FAKE_GH_PAGES="1")
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("5 unread", refused.stdout)

    def test_a_failed_read_never_passes_and_saves_nothing(self):
        self.set_gh(issue=[gh_comment(11)])
        r = self.run_script("check", "--pr", PR, FAKE_GH_FAIL="1")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertFalse(self.state.exists())
        r = self.run_script("ack", "--pr", PR, FAKE_GH_FAIL="1")
        self.assertEqual(r.returncode, 2, "ack never fetches and has nothing saved to ack: " + r.stdout + r.stderr)
        self.assertFalse(self.state.exists())
        r = self.run_script("check", "--pr", PR, COMMENT_SYNC_GH_BIN=str(self.dir / "no-such-gh"))
        self.assertEqual(r.returncode, 3)

    def test_unparseable_answer_is_a_failed_read(self):
        self.gh_data.write_text(json.dumps({"repos/octo/repo/issues/7/comments": {"message": "Not Found"}, "repos/octo/repo/pulls/7/comments": []}))
        self.assertEqual(self.run_script("check", "--pr", PR).returncode, 3)

    def test_a_broken_state_file_fails_the_gate(self):
        self.state.parent.mkdir(parents=True)
        self.state.write_text("{not json")
        self.assertEqual(self.run_script("check", "--pr", PR).returncode, 3)

    def test_state_is_replaced_whole_and_holds_ids_only(self):
        self.set_gh(issue=[gh_comment(11)], review=[gh_comment(12)])
        self.run_script("check", "--pr", PR)
        self.run_script("ack", "--pr", PR)
        state = json.loads(self.state.read_text())
        self.assertEqual(state, {"pr:" + PR: ["issue:11", "review:12"]})
        self.assertEqual([p.name for p in self.state.parent.iterdir()], [self.state.name], "no temporary file is left behind")
        self.assertNotIn("rename", self.state.read_text())

    def test_bad_arguments_exit_2(self):
        for args in (["check", "--pr", "not-a-pr"], ["check", "--shartifact", "../x"], ["check"], ["check", "--pr", PR, "--shartifact", "abc"],
                     ["check", "--pr", "../..#1"], ["check", "--pr", "octo/..#1"], ["check", "--pr", "./repo#1"], ["ack", "--pr", "../..#1", "--ids", "issue:1"],
                     ["ack", "--pr", PR], ["ack", "--pr", PR, "--ids", ","]):
            with self.subTest(args=args):
                self.assertEqual(self.run_script(*args).returncode, 2)

    def test_dot_segment_refs_never_reach_gh(self):
        calls = self.dir / "gh-calls"
        spy = self.dir / "spy-gh"
        spy.write_text('#!/bin/sh\necho "$@" >> %s\nexit 1\n' % calls)
        spy.chmod(0o755)
        for ref in ("../..#1", "octo/..#1", "./repo#1"):
            r = self.run_script("check", "--pr", ref, COMMENT_SYNC_GH_BIN=str(spy))
            self.assertEqual(r.returncode, 2, ref)
        self.assertFalse(calls.exists(), "gh was run for a dot-segment ref")

    def test_ack_marks_only_what_check_saw_and_a_later_comment_stays_unread(self):
        self.set_gh(issue=[gh_comment(1, body="c1"), gh_comment(2, body="c2")])
        self.assertEqual(self.run_script("check", "--pr", PR).returncode, 1)
        self.set_gh(issue=[gh_comment(1, body="c1"), gh_comment(2, body="c2"), gh_comment(3, "late", body="c3 arrived after check")])  # posted between check and ack
        self.assertEqual(self.run_script("ack", "--pr", PR, FAKE_GH_FAIL="1").returncode, 0, "ack does not fetch, so a dead gh cannot matter")
        self.assertEqual(json.loads(self.state.read_text()), {"pr:" + PR: ["issue:1", "issue:2"]})
        again = self.run_script("check", "--pr", PR)
        self.assertEqual(again.returncode, 1, again.stdout + again.stderr)
        self.assertIn("1 unread", again.stdout)
        self.assertIn("c3 arrived after check", again.stdout)
        self.assertNotIn("c1", again.stdout)
        self.assertEqual(self.run_script("ack", "--pr", PR).returncode, 0)
        self.assertEqual(self.run_script("check", "--pr", PR).returncode, 0)

    def test_ack_with_ids_marks_exactly_those_and_keeps_the_rest_pending(self):
        self.set_gh(issue=[gh_comment(1), gh_comment(2)])
        self.run_script("check", "--pr", PR)
        self.assertEqual(self.run_script("ack", "--pr", PR, "--ids", "issue:1").returncode, 0)
        self.assertEqual(json.loads(self.state.read_text()), {"pr:" + PR: ["issue:1"], "pending:pr:" + PR: ["issue:2"]})
        again = self.run_script("check", "--pr", PR)
        self.assertEqual(again.returncode, 1)
        self.assertIn("1 unread", again.stdout)

    def test_a_second_ack_has_nothing_left_to_ack(self):
        self.set_gh(issue=[gh_comment(1)])
        self.run_script("check", "--pr", PR)
        self.assertEqual(self.run_script("ack", "--pr", PR).returncode, 0)
        self.assertEqual(self.run_script("ack", "--pr", PR).returncode, 2)

    # shartifacts

    def test_shartifact_owner_comment_refuses_agent_comment_does_not(self):
        self.server.comments["/api/artifacts/abc123/comments"] = [
            {"id": "a1", "author": "agent", "body": "my own reply", "created_at": "2026-12-03T01:00:00Z"}]
        self.assertEqual(self.run_script("check", "--shartifact", "abc123").returncode, 0)
        self.server.comments["/api/artifacts/abc123/comments"].append({"id": "o1", "author": "you", "body": "which are these?", "created_at": "2026-12-03T02:00:00Z"})
        refused = self.run_script("check", "--shartifact", "abc123")
        self.assertEqual(refused.returncode, 1)
        self.assertIn("which are these?", refused.stdout)
        self.assertNotIn("my own reply", refused.stdout)
        self.assertEqual(self.run_script("ack", "--shartifact", "abc123").returncode, 0)
        self.assertEqual(self.run_script("check", "--shartifact", "abc123").returncode, 0)

    def test_shartifact_unreachable_page_is_a_failed_read(self):
        self.assertEqual(self.run_script("check", "--shartifact", "missing").returncode, 3)

    # exit 4: a transient outage (still a failure; the gate must not pass on it). Everything else is exit 3.

    def test_gh_transient_stderr_is_exit_4(self):
        self.set_gh(issue=[gh_comment(11)])
        for stderr in ("gh: Internal Server Error (HTTP 502)", "gh: API rate limit exceeded (HTTP 429)", "dial tcp: connection refused",
                       "read tcp: connection reset by peer", "i/o timeout", "dial tcp: lookup api.github.com: could not resolve host", "net/http: TLS handshake timeout", "request timed out", "gh: (HTTP 503)"):
            r = self.run_script("check", "--pr", PR, FAKE_GH_STDERR=stderr)
            self.assertEqual(r.returncode, 4, stderr + "\n" + r.stdout + r.stderr)
            self.assertFalse(self.state.exists(), "an outage saves nothing")

    def test_gh_unknown_or_auth_stderr_stays_exit_3(self):
        self.set_gh(issue=[gh_comment(11)])
        for stderr in ("gh: HTTP 401: Bad credentials", "gh: Resource not accessible (HTTP 403)", "gh: Not Found (HTTP 404)", "gh auth login required", "something odd happened"):
            r = self.run_script("check", "--pr", PR, FAKE_GH_STDERR=stderr)
            self.assertEqual(r.returncode, 3, stderr + "\n" + r.stdout + r.stderr)

    def test_missing_gh_binary_stays_exit_3(self):
        self.assertEqual(self.run_script("check", "--pr", PR, COMMENT_SYNC_GH_BIN=str(self.dir / "no-such-gh")).returncode, 3)

    def test_shartifact_5xx_and_429_are_exit_4_and_404_is_exit_3(self):
        self.server.comments["/api/artifacts/down/comments"] = []
        self.server.comments["/api/artifacts/limited/comments"] = []
        self.server.comments["/api/artifacts/ok/comments"] = []
        self.assertEqual(self.run_script("check", "--shartifact", "down").returncode, 4)
        self.assertEqual(self.run_script("check", "--shartifact", "limited").returncode, 4)
        self.assertEqual(self.run_script("check", "--shartifact", "missing").returncode, 3)
        self.assertEqual(self.run_script("check", "--shartifact", "ok").returncode, 0)

    def test_shartifact_unreachable_host_is_exit_4(self):
        r = self.run_script("check", "--shartifact", "ok", COMMENT_SYNC_SHARTIFACTS_URL="http://127.0.0.1:1/api/artifacts")
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)

    def test_gh_that_hangs_past_the_call_limit_is_exit_4(self):
        # The real call limit is 120 s; a copy of the script with a 2 s limit runs here, so the hang is a real kill, not a mock.
        short = self.dir / "comment-sync-short-limit"
        short.write_text(SCRIPT.read_text().replace("CALL_TIMEOUT = 120  #", "CALL_TIMEOUT = 2  #", 1))
        self.assertIn("CALL_TIMEOUT = 2  #", short.read_text())
        self.set_gh(issue=[gh_comment(11)])
        r = subprocess.run([sys.executable, "-I", str(short), "check", "--pr", PR], capture_output=True, text=True, timeout=60, env=self.env(FAKE_GH_HANG="1"))
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        self.assertFalse(self.state.exists(), "an outage saves nothing")

    # log

    def test_log_rows_name_the_action_and_never_carry_comment_text(self):
        self.set_gh(issue=[gh_comment(11)])
        self.run_script("check", "--pr", PR)
        self.run_script("ack", "--pr", PR)
        self.run_script("check", "--pr", PR)
        self.run_script("check", "--pr", PR, FAKE_GH_FAIL="1")
        rows = self.log_rows()
        self.assertEqual([(r["command"], r["outcome"]) for r in rows], [("check", "unread"), ("ack", "acked"), ("check", "clean"), ("check", "failed")])
        self.assertEqual(rows[0]["unread"], 1)
        self.assertEqual(rows[0]["target"], "pr:" + PR)
        self.assertTrue(all("duration_ms" in r and r["ts"].endswith("Z") for r in rows))
        text = self.log.read_text()
        for leaked in ("please rename", "reviewer", "ghp_"):
            self.assertNotIn(leaked, text)

    def test_the_record_survives_the_terminal_per_log_probe(self):
        self.set_gh(issue=[gh_comment(11)])
        # log-probe runs the command in a scratch HOME and reports the JSON lines it left; the state and log paths are left to follow that home.
        env = {k: v for k, v in self.env().items() if k not in ("COMMENT_SYNC_LOG", "COMMENT_SYNC_STATE_PATH")}
        done = subprocess.run([sys.executable, str(LOG_PROBE), "--expect", '"script": "comment-sync".*"outcome": "unread"', "--env", "COMMENT_SYNC_GH_BIN=" + str(self.gh),
                               "--env", "FAKE_GH_DATA=" + str(self.gh_data), "--", sys.executable, "-I", str(SCRIPT), "check", "--pr", PR],
                              capture_output=True, text=True, timeout=120, env=dict(env, XDG_STATE_HOME=str(self.dir / "probe-state")))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("PASS", done.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
