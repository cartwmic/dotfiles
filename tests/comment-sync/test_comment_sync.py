"""comment-sync (dot_local/share/agent-harness/comment_sync.py): the gate that refuses a write while comments are unread.

The command tests run the real script. GitHub is a stand-in `gh` (a small Python script that answers REST and GraphQL requests from a JSON file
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
SCRIPT = ROOT / "dot_local/share/agent-harness/comment_sync.py"
COMMAND = [os.environ["COMMENT_SYNC_TEST_BIN"]] if os.environ.get("COMMENT_SYNC_TEST_BIN") else [sys.executable, "-I", str(SCRIPT)]
LOG_PROBE = ROOT / "dot_local/share/agent-harness/bin/executable_log-probe"
PR = "octo/repo#7"
CREATED = "2026-12-03T01:02:03Z"
T1, T2 = "2026-12-04T09:30:00Z", "2026-12-05T09:30:00Z"
SECRET_BODY = "please rename the flag before you merge, token-looking-text-ghp_NOTREAL"

FAKE_GH = """#!/usr/bin/env python3
import json, os, sys
sys.path.insert(0, "@SUPPORT@")
from graphql_fields import answer, page_cursor
data = json.load(open(os.environ["FAKE_GH_DATA"]))
if os.environ.get("FAKE_GH_FAIL"):
    sys.exit(4)
if os.environ.get("FAKE_GH_HANG"):
    import signal
    signal.pause()  # Only the comment checker's timeout should end this fake request.
if os.environ.get("FAKE_GH_STDERR"):
    sys.stderr.write(os.environ["FAKE_GH_STDERR"] + "\\n")
    sys.exit(1)
if sys.argv[1:3] == ["api", "graphql"]:
    fields = dict(arg.split("=", 1) for arg in sys.argv[4::2])
    assert fields["owner"] == "octo" and fields["name"] == "repo" and fields["number"] == "7"
    assert sys.argv[sys.argv.index("number=7") - 1] == "-F"
    paged_by = page_cursor(fields["query"], "reviews")
    assert paged_by
    if "graphql" in data:
        print(data["graphql"])
        sys.exit(0)
    if "reviews" not in data:
        sys.exit("HTTP 404")
    items = data["reviews"]
    start = int(fields.get(paged_by, "0"))
    end = start + 2 if os.environ.get("FAKE_GH_PAGES") else len(items)
    info = {"hasNextPage": end < len(items), "endCursor": str(end)}
    reviews = {"nodes": items[start:end], "pageInfo": info}
    print(json.dumps(answer(fields["query"], {"repository": {"pullRequest": {"reviews": reviews}}})))
    sys.exit(0)
path = sys.argv[-1]
if path == "graphql":
    query = next(arg for arg in sys.argv if arg.startswith("query="))
    print(json.dumps(answer(query[6:], data["threads"])))
    sys.exit(0)
if os.environ.get("FAKE_GH_PAGES") and data.get(path):
    items = data[path]
    for i in range(0, len(items) if "--paginate" in sys.argv else 2, 2):  # --paginate prints one array per page, back to back
        sys.stdout.write(json.dumps(items[i:i + 2]))
elif path in data:
    sys.stdout.write(json.dumps(data[path]))
else:
    sys.stderr.write("404 " + path)
    sys.exit(1)
""".replace("@SUPPORT@", str(ROOT / "tests/support"))


MARKERS = ("<!-- agent-comment -->", "<!-- comment-sync:agent -->", "<!-- merge-gate-review -->")  # old ways to mark an agent's comment


def gh_comment(cid, login="reviewer", body=SECRET_BODY):
    return {"id": cid, "user": {"login": login}, "created_at": CREATED, "body": body}


def gh_review(cid, state, body=SECRET_BODY, **fields):
    return {"fullDatabaseId": str(cid), "state": state, "body": body, "submittedAt": CREATED, "updatedAt": CREATED,
            "author": {"login": "reviewer", "__typename": "User"}, **fields}


class GitHubData:
    """For a test that keeps the stand-in's answers in self.gh_data."""

    def set_gh(self, issue=None, review=None, reviews=None):
        self.gh_data.write_text(json.dumps({
            "repos/octo/repo/issues/7/comments": issue or [],
            "repos/octo/repo/pulls/7/comments": review or [],
            "reviews": reviews or [],
        }))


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


class CommandCase(GitHubData, unittest.TestCase):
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

    def env(self, **extra):
        env = {"PATH": os.environ["PATH"], "HOME": self.tmp.name, "COMMENT_SYNC_STATE_PATH": str(self.state), "COMMENT_SYNC_LOG": str(self.log),
               "COMMENT_SYNC_GH_BIN": str(self.gh), "FAKE_GH_DATA": str(self.gh_data),
               "COMMENT_SYNC_SHARTIFACTS_URL": "http://127.0.0.1:%d/api/artifacts" % self.server.server_address[1]}
        env.update(extra)
        return env

    def run_script(self, *args, **env):
        return subprocess.run([*COMMAND, *args], capture_output=True, text=True, timeout=60, cwd=self.dir, env=self.env(**env))

    def log_rows(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]


class RevisionTests(CommandCase):
    key = "pr:" + PR
    pending = "pending:" + key

    def seed(self, seen, pending=None):
        self.state.parent.mkdir(exist_ok=True)
        state = {self.key: seen}
        if pending is not None:
            state[self.pending] = pending
        self.state.write_text(json.dumps(state))

    def saved(self):
        return json.loads(self.state.read_text())

    def check(self, code, **env):
        result = self.run_script("check", "--pr", PR, **env)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stdout

    def ack(self, *ids):
        args = ["--ids", ",".join(ids)] if ids else []
        result = self.run_script("ack", "--pr", PR, *args)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_review_page_preserves_edit_time_and_rejects_partial_data(self):
        node = gh_review(5000000001, "COMMENTED", updatedAt=T1)
        self.set_gh(reviews=[gh_review(1, "PENDING"), gh_review(2, "PENDING"), node])
        self.check(1, FAKE_GH_PAGES="1")
        self.assertEqual(self.saved()[self.pending], ["reviewsum:5000000001@" + T1])
        reviews = {"nodes": [node], "pageInfo": {"hasNextPage": False}}
        response = {"data": {"repository": {"pullRequest": {"reviews": reviews}}}, "errors": [{"message": "partial data"}]}
        self.bad_page(response)

    def bad_page(self, response):
        data = json.loads(self.gh_data.read_text())
        self.gh_data.write_text(json.dumps(dict(data, graphql=json.dumps(response))))
        before = self.state.read_bytes() if self.state.exists() else None
        self.check(3)
        self.assertEqual(self.state.read_bytes() if self.state.exists() else None, before)

    def test_review_page_rejects_malformed_shapes(self):
        def page(nodes, **info):
            return {"data": {"repository": {"pullRequest": {"reviews": {"nodes": nodes, "pageInfo": info}}}}}

        for response in ({}, {"errors": [{"message": "failed"}]},
                         page(None, hasNextPage=False), page([None], hasNextPage=False),
                         page([{"state": "APPROVED"}], hasNextPage=False), page([]),
                         page([], hasNextPage=True)):
            with self.subTest(response=response):
                self.bad_page(response)

    def test_attribution_must_start_the_comment_and_name_its_author(self):
        reply = "> [!NOTE]\n> 🤖 Agent-assisted reply for @octo-owner\n\nFixed."
        comments = [gh_comment(1, "other", reply), gh_comment(2, "octo-owner", "Here is what it said:\n" + reply),
                    gh_comment(3, "alice", reply.replace("octo-owner", "alice2")),
                    gh_comment(4, "Octo-Owner", "\r\n" + reply.replace("\n", "\r\n")),
                    gh_comment(5, "octo-owner", reply.split("\n\n")[0])]
        comments.extend(dict(gh_comment(i, "octo-owner", reply), updated_at=t)
                        for i, t in enumerate((CREATED, "2026-12-03T01:02:06Z", T1), 6))
        self.set_gh(issue=comments, review=[gh_comment(9, "octo-owner", reply)],
                    reviews=[gh_review(10, "APPROVED", reply, author={"login": "octo-owner"})])
        self.check(1)
        self.assertEqual(self.saved()[self.pending], [item + "@" + CREATED for item in ("issue:1", "issue:2", "issue:3", "reviewsum:10")])

    def test_upgrade_is_saved_even_when_pending_already_matches(self):
        tokens = ["issue:1@" + t for t in (T1, T2)]
        self.seed(["issue:1"], tokens)
        self.set_gh(issue=[dict(gh_comment(1), created_at=t) for t in (T1, T2)])
        self.check(0)
        self.assertEqual(self.saved()[self.key], tokens)
        inode = self.state.stat().st_ino
        self.check(0)
        self.assertEqual(self.state.stat().st_ino, inode)

    def test_review_display_time_and_revision_fallbacks(self):
        for submitted, updated, at, token in ((CREATED, T1, CREATED, "@" + T1), (CREATED, "", CREATED, "@" + CREATED),
                                              (None, T1, T1, "@" + T1), (None, None, "", "")):
            self.set_gh(reviews=[gh_review(1, "APPROVED", submittedAt=submitted, updatedAt=updated)])
            self.assertIn("reviewer  " + at + "  [APPROVED]", self.check(1))
            self.assertEqual(self.saved()[self.pending], ["reviewsum:1" + token])

    def test_seen_matches_a_legacy_id_or_the_exact_revision(self):
        self.seed(["issue:1", "issue:2@" + T1, "issue:3@" + T1])
        self.set_gh(issue=[dict(gh_comment(i), created_at=t) for i, t in enumerate((T2, T1, T2, None), 1)])
        for _ in range(2):
            self.check(1)
            self.assertEqual(self.log_rows()[-1]["unread_ids"], [self.key + ":issue:3@" + T2, self.key + ":issue:4"])
            self.assertEqual(self.saved()[self.pending], ["issue:1@" + T2, "issue:2@" + T1, "issue:3@" + T2, "issue:4"])

    def test_explicit_revision_only_clears_that_revision(self):
        self.seed(["issue:1", "issue:1@" + CREATED], ["issue:1@" + T2, "issue:2@" + T1])
        self.ack("issue:1@" + T1, "issue:2@" + T1, "issue:3")
        self.assertEqual(self.saved(), {self.key: ["issue:1@" + T1, "issue:2@" + T1, "issue:3"], self.pending: ["issue:1@" + T2]})

    def test_a_bare_id_is_trusted_only_for_a_comment_with_one_time(self):
        for updated in (CREATED, None, "2026-12-03T01:02:04Z", "2026-12-03T01:02:06Z"):
            self.seed(["issue:1"])
            self.set_gh(issue=[dict(gh_comment(1), updated_at=updated)])
            edited = updated not in (None, CREATED)
            self.check(int(edited))
            self.assertEqual(self.saved()[self.key], ["issue:1" if edited else "issue:1@" + CREATED])

    def test_a_bare_id_never_covers_the_edited_one_of_two_versions_in_one_read(self):
        first = gh_comment(1, body="Fine.")
        edited = dict(gh_comment(1, body="Stop."), updated_at=T1)
        for order in ([first, edited], [edited, first]):
            self.seed(["issue:1"])
            self.set_gh(issue=order)
            shown = self.check(1)
            self.assertIn("Stop.", shown)
            self.assertNotIn("Fine.", shown)
            self.assertEqual(self.saved()[self.key], ["issue:1@" + CREATED])
            self.set_gh(issue=[edited])
            self.assertIn("Stop.", self.check(1))

    def test_a_bare_id_never_covers_an_edited_comment_however_it_was_saved(self):
        note = "> [!NOTE]\n> 🤖 Agent-assisted reply for @octo\n\nFixed."
        for before in (note, "Rename foo."):
            for updated in ("2026-12-03T05:00:00Z", "2026-12-03T01:02:04Z"):
                for saved_by_ack, checks in ((False, 0), (False, 1), (True, 0), (True, 1)):
                    with self.subTest(before=before, updated=updated, saved_by_ack=saved_by_ack, checks=checks):
                        self.seed([] if saved_by_ack else ["issue:12"])
                        if saved_by_ack:
                            self.ack("issue:12")
                        self.set_gh(issue=[gh_comment(12, "octo", before)])
                        for _ in range(checks):
                            self.check(0)
                        self.set_gh(issue=[dict(gh_comment(12, "octo", "Stop, do not merge."), updated_at=updated)])
                        for _ in range(2):
                            self.assertIn("Stop, do not merge.", self.check(1))
                        self.ack()
                        self.check(0)
                        self.assertEqual(self.saved()[self.key], ["issue:12@" + updated])

    def test_a_marker_never_hides_a_comment_of_any_kind(self):
        bodies = [body for marker in MARKERS for body in (marker, marker + "\nPlease remove this.", "Please remove this:\n\n```html\n" + marker)]
        comments = [gh_comment(i, "alice", body) for i, body in enumerate(bodies)]
        self.set_gh(issue=comments, review=comments, reviews=[gh_review(i, "CHANGES_REQUESTED", body) for i, body in enumerate(bodies)])
        self.check(1)
        self.assertEqual(len(self.saved()[self.pending]), 3 * len(bodies))

    def test_an_older_revision_never_replaces_a_newer_seen_one(self):
        old, new, odd, bare = "issue:1@" + T1, "issue:1@" + T2, "issue:1@oops", "issue:1"
        for existing, candidates, kept in (([new], [old], new), ([old], [new], new), ([new], [bare], new), ([bare], [old], old),
                                           ([], [bare], bare), ([], [old, new], new), ([odd], [old], old), ([odd, new], [old], new), ([odd], [bare], bare)):
            self.seed(existing)
            self.ack(*candidates)
            self.assertEqual(self.saved()[self.key], [kept])

    def test_the_log_shows_a_target_but_never_a_setting(self):
        for text in ("shartifact:planted-words", "repos/a/b/issues/1/comments"):
            path = self.dir / text
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{")
            result = self.run_script("check", "--pr", PR, COMMENT_SYNC_STATE_PATH=text)
            self.assertEqual(result.returncode, 3)
            self.assertIn(text, result.stderr)
            self.assertEqual(self.log_rows()[-1]["target"], self.key)
            self.assertNotIn(text, self.log.read_text())


class CommentSyncTests(CommandCase):

    def test_unread_comments_refuse_then_ack_then_clean(self):
        self.set_gh(issue=[gh_comment(11)], review=[gh_comment(12, "other")])
        refused = self.run_script("check", "--pr", PR)
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("2 unread", refused.stdout)
        self.assertIn("reviewer", refused.stdout)
        self.assertIn("other", refused.stdout)
        self.assertIn("please rename the flag", refused.stdout)
        self.assertEqual(json.loads(self.state.read_text()), {"pending:pr:" + PR: ["issue:11@" + CREATED, "review:12@" + CREATED]},
                         "check alone marks nothing seen; it saves what it saw")
        self.assertEqual(self.run_script("ack", "--pr", PR).returncode, 0)
        self.assertEqual(self.run_script("check", "--pr", PR).returncode, 0)

    def test_an_agents_note_is_skipped_but_never_what_a_person_adds(self):
        body = "> [!NOTE]\n> 🤖 Agent-assisted reply for @octo\n\nWhy is this here?"
        note = gh_comment(30, "octo", body) | {"updated_at": "2026-12-03T01:02:06Z"}
        self.set_gh(review=[note])
        self.assertEqual(self.run_script("check", "--pr", PR).returncode, 0, "a moved time alone does not show it")
        reply = gh_comment(31, "octo", "do not merge yet") | {"in_reply_to_id": 30}
        self.set_gh(review=[note, reply])
        unread = self.run_script("check", "--pr", PR)
        self.assertEqual(unread.returncode, 1, "a person's reply under the note counts")
        self.assertIn("review:31", unread.stdout)
        self.assertNotIn("review:30", unread.stdout)
        self.run_script("ack", "--pr", PR)
        self.assertEqual(self.run_script("check", "--pr", PR).returncode, 0)

    def test_a_review_is_shown_even_when_it_starts_with_its_authors_own_note(self):
        """The note marks an agent's comment or reply. A review can hold a verdict, so nobody's is skipped for it."""
        for i, state in enumerate(("CHANGES_REQUESTED", "APPROVED", "COMMENTED", "DISMISSED"), 33):
            with self.subTest(state):
                body = "> [!NOTE]\n> 🤖 Agent-assisted reply for @octo\n\nPlease revert the change."
                self.set_gh(reviews=[gh_review(i, state, body, author={"login": "octo", "__typename": "User"})])
                shown = self.run_script("check", "--pr", PR)
                self.assertEqual(shown.returncode, 1, shown.stdout + shown.stderr)
                self.assertIn("[%s]" % state, shown.stdout)
                self.assertEqual(self.run_script("ack", "--pr", PR).returncode, 0)
                self.assertEqual(self.run_script("check", "--pr", PR).returncode, 0, "it is shown once")

    def test_an_id_saved_without_a_time_never_covers_an_edited_comment(self):
        edited = "2026-12-03T01:02:04Z"
        self.assertEqual(self.run_script("ack", "--pr", PR, "--ids", "issue:12").returncode, 0)
        self.set_gh(issue=[gh_comment(12, body="Stop, do not merge.") | {"updated_at": edited}])
        unread = self.run_script("check", "--pr", PR)
        self.assertEqual(unread.returncode, 1, unread.stdout)
        self.assertIn("issue:12", unread.stdout)
        self.assertEqual(self.run_script("ack", "--pr", PR).returncode, 0)
        self.assertEqual(self.run_script("check", "--pr", PR).returncode, 0)
        self.assertEqual(json.loads(self.state.read_text())["pr:" + PR], ["issue:12@" + edited])

    def test_a_marker_never_hides_a_comment(self):
        self.set_gh(issue=[gh_comment(5, body=MARKERS[0])], review=[gh_comment(6, body=MARKERS[1])], reviews=[gh_review(7, "CHANGES_REQUESTED", MARKERS[2])])
        self.assertEqual(self.run_script("check", "--pr", PR).returncode, 1)
        self.assertEqual(len(self.log_rows()[-1]["unread_ids"]), 3)

    def test_from_lists_only_that_persons_comments_and_their_open_threads(self):
        def thread(cid, login, body="why this?", resolved=False):
            return {"isResolved": resolved, "comments": {"nodes": [{"databaseId": None, "fullDatabaseId": cid, "createdAt": CREATED, "body": body, "author": login and {"login": login}}]}}

        def answer(comments, threads, reviews=()):
            self.gh_data.write_text(json.dumps({
                "repos/octo/repo/issues/7/comments": comments, "repos/octo/repo/pulls/7/comments": [], "reviews": list(reviews),
                "threads": {"repository": {"pullRequest": {"reviewThreads": {"nodes": threads, "pageInfo": {"hasNextPage": False}}}}}}))

        note = "> [!NOTE]\n> 🤖 Agent-assisted reply for @octo\n\ndone"
        others = [thread(20, "other"), thread(21, None), thread(22, "octo", resolved=True), thread(23, "octo", note)]
        answer([gh_comment(11), gh_comment(12, "octo[bot]"), gh_comment(13, "Octo", note)], others, [gh_review(15, "APPROVED")])
        self.assertEqual(self.run_script("check", "--pr", PR, "--from", "octo").returncode, 0)
        answer([gh_comment(11), gh_comment(14, "Octo", "please wait")], others + [thread(24, "Octo")])
        refused = self.run_script("check", "--pr", PR, "--from", "octo")
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("issue:14", refused.stdout)
        self.assertIn("review:24", refused.stdout)
        self.assertEqual(self.log_rows()[-1]["unread_ids"], ["pr:%s:issue:14@%s" % (PR, CREATED), "pr:%s:review:24@%s" % (PR, CREATED)])
        self.assertEqual(self.log_rows()[-1]["from"], "octo")
        self.run_script("ack", "--pr", PR)
        still = self.run_script("check", "--pr", PR, "--from", "octo")
        self.assertEqual(still.returncode, 1, "an open thread is resolved on GitHub, not acked")
        self.assertNotIn("issue:14", still.stdout)
        self.assertIn("issue:11", self.run_script("check", "--pr", PR).stdout, "without --from every person's comments count")
        self.assertIsNone(self.log_rows()[-1]["from"])
        own = gh_review(16, "COMMENTED", "please split this", author={"login": "octo", "__typename": "User"})
        answer([], [], [own])
        self.assertIn("reviewsum:16", self.run_script("check", "--pr", PR, "--from", "octo").stdout, "that person's review summary counts too")
        words = "planted words"
        self.assertEqual(self.run_script("check", "--pr", PR, "--from", words).returncode, 0)
        self.assertEqual(self.log_rows()[-1]["from"], "(invalid)")
        for bad in (thread("planted words", "octo"), thread(26, "octo") | {"comments": {"nodes": [{"fullDatabaseId": 26, "createdAt": words, "body": "why?", "author": {"login": "octo"}}]}}):
            answer([], [bad])
            self.assertEqual(self.run_script("check", "--pr", PR, "--from", "octo").returncode, 3, "a thread without a usable id and time never passes")
        self.assertNotIn("planted", self.log.read_text() + self.state.read_text())
        answer([], [{"isResolved": False}])
        self.assertEqual(self.run_script("check", "--pr", PR, "--from", "octo").returncode, 3, "a thread it cannot read never passes")
        self.assertEqual(self.run_script("check", "--shartifact", "page", "--from", "octo").returncode, 2)

    def test_from_skips_an_agents_note_but_never_a_persons_reply_under_it(self):
        note = gh_comment(30, "octo", "> [!NOTE]\n> 🤖 Agent-assisted reply for @octo\n\nWhy is this here?")
        thread = {"fullDatabaseId": "30", "createdAt": CREATED, "body": note["body"], "author": {"login": "octo"}}

        def check(*replies, resolved=False):
            self.gh_data.write_text(json.dumps({
                "repos/octo/repo/issues/7/comments": [], "repos/octo/repo/pulls/7/comments": [note, *replies], "reviews": [],
                "threads": {"repository": {"pullRequest": {"reviewThreads": {"nodes": [{"isResolved": resolved, "comments": {"nodes": [thread]}}], "pageInfo": {"hasNextPage": False}}}}}}))
            return self.run_script("check", "--pr", PR, "--from", "octo")

        self.assertEqual(check().returncode, 0, "the agent's own open thread never blocks")
        reply = gh_comment(31, "octo", "do not merge yet") | {"in_reply_to_id": 30}
        for resolved in (False, True):
            blocked = check(reply, resolved=resolved)
            self.assertEqual(blocked.returncode, 1, "a person's reply under the note blocks, resolved thread or not")
            self.assertIn("review:31", blocked.stdout)
            self.assertNotIn("review:30", blocked.stdout)
        self.run_script("ack", "--pr", PR)
        self.assertEqual(check(reply).returncode, 0, "handled")

    def test_from_stops_on_a_bare_verdict_and_on_a_comment_edited_after_it_was_read(self):
        no_threads = {"repository": {"pullRequest": {"reviewThreads": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}}

        def check(comments=(), reviews=()):
            self.gh_data.write_text(json.dumps({
                "repos/octo/repo/issues/7/comments": list(comments), "repos/octo/repo/pulls/7/comments": [], "reviews": list(reviews), "threads": no_threads}))
            return self.run_script("check", "--pr", PR, "--from", "octo")

        verdict = gh_review(40, "CHANGES_REQUESTED", "", author={"login": "octo", "__typename": "User"})
        blocked = check(reviews=[verdict])
        self.assertEqual(blocked.returncode, 1, blocked.stdout + blocked.stderr)
        self.assertIn("reviewsum:40", blocked.stdout)
        read = gh_comment(41, "octo", "looks fine") | {"updated_at": CREATED}
        self.assertEqual(check([read]).returncode, 1)
        self.assertEqual(self.run_script("ack", "--pr", PR).returncode, 0)
        self.assertEqual(check([read]).returncode, 0, "read and acknowledged")
        edited = check([read | {"body": "do not merge", "updated_at": T1}])
        self.assertEqual(edited.returncode, 1, "the edit counts as unread")
        self.assertIn("issue:41", edited.stdout)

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

    def test_bodyless_change_request_blocks_until_ack(self):
        self.set_gh(reviews=[gh_review(99, "CHANGES_REQUESTED", body=None, submittedAt=T1, updatedAt=T1)])
        result = self.run_script("check", "--pr", PR)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("reviewsum:99", result.stdout)
        self.assertIn("CHANGES_REQUESTED", result.stdout)
        self.assertIn(T1, result.stdout)
        self.assertEqual(self.run_script("ack", "--pr", PR).returncode, 0)
        self.assertEqual(json.loads(self.state.read_text()), {"pr:" + PR: ["reviewsum:99@" + T1]})
        self.assertEqual(self.run_script("check", "--pr", PR).returncode, 0)

    def test_paginated_reviews_keep_human_verdicts_and_nonempty_comments(self):
        self.set_gh(reviews=[
            gh_review(1, "APPROVED", body=""),
            gh_review(2, "COMMENTED", body="   "),
            gh_review(3, "PENDING"),
            gh_review(4, "APPROVED", author={"__typename": "Bot", "login": "ci"}),
            gh_review(5, "CHANGES_REQUESTED", author={"__typename": "User", "login": "ci[bot]"}),
            gh_review(6, "COMMENTED", body="> [!NOTE]\n> 🤖 Agent-assisted reply for @reviewer\n\nDone."),
            gh_review(7, "DISMISSED", body=""),
            gh_review(8, "COMMENTED", body="please explain", author=None),
        ])
        result = self.run_script("check", "--pr", PR, FAKE_GH_PAGES="1")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("4 unread", result.stdout)
        self.assertIn("reviewsum:8  ?  ", result.stdout)
        for expected in ("APPROVED", "DISMISSED", "COMMENTED", "please explain"):
            self.assertIn(expected, result.stdout)
        self.assertEqual(self.log_rows()[-1]["unread_ids"], ["pr:%s:reviewsum:%d@%s" % (PR, i, CREATED) for i in (1, 6, 7, 8)])

    def test_review_read_failure_discards_even_successful_comment_reads(self):
        cycle = json.dumps({"data": {"repository": {"pullRequest": {
            "reviews": {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "1"}}}}}})
        for response in (None, "not-json", cycle):
            with self.subTest(response=response):
                self.set_gh(issue=[gh_comment(11)])
                data = json.loads(self.gh_data.read_text())
                if response is None:
                    del data["reviews"]  # gh exits nonzero for a missing resource
                else:
                    data["graphql"] = response
                self.gh_data.write_text(json.dumps(data))
                result = self.run_script("check", "--pr", PR)
                self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
                self.assertIn("graphql", result.stderr)
                self.assertFalse(self.state.exists())
                self.assertIn("graphql", self.log_rows()[-1]["error"])

    def test_edits_after_check_survive_ack_and_replace_previous_revisions(self):
        comment = dict(gh_comment(11), updated_at=T1)
        review = gh_review(11, "COMMENTED", submittedAt="submitted", updatedAt=T1)
        self.set_gh(issue=[comment], review=[comment], reviews=[review])
        self.assertEqual(self.run_script("check", "--pr", PR).returncode, 1)
        comment.update(body="edited comment", updated_at=T2)
        review.update(body="edited review", updatedAt=T2)
        self.set_gh(issue=[comment], review=[comment], reviews=[review])
        self.assertEqual(self.run_script("ack", "--pr", PR).returncode, 0)
        ids = ["issue:11", "review:11", "reviewsum:11"]
        self.assertEqual(json.loads(self.state.read_text()), {"pr:" + PR: [i + "@" + T1 for i in ids]})
        result = self.run_script("check", "--pr", PR)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("3 unread", result.stdout)
        self.assertIn("edited comment", result.stdout)
        self.assertIn("edited review", result.stdout)
        self.assertIn("submitted", result.stdout)
        self.assertEqual(self.run_script("ack", "--pr", PR).returncode, 0)
        self.assertEqual(json.loads(self.state.read_text()), {"pr:" + PR: [i + "@" + T2 for i in ids]})
        acks = [row["acked_ids"] for row in self.log_rows() if row["command"] == "ack"]
        self.assertEqual(acks, [["pr:" + PR + ":" + i + rev for i in ids] for rev in ("@" + T1, "@" + T2)])
        self.assertNotIn("edited", self.log.read_text())
        self.assertEqual(self.run_script("check", "--pr", PR).returncode, 0)

    def test_bare_seen_id_upgrades_once_then_edits_are_unread(self):
        self.state.parent.mkdir(parents=True)
        self.state.write_text(json.dumps({"pr:" + PR: ["issue:1"]}))
        self.check_bare_id_upgrade()

    def test_ack_by_id_before_check_upgrades_once_then_edits_are_unread(self):
        self.assertEqual(self.run_script("ack", "--pr", PR, "--ids", "issue:1").returncode, 0)
        self.check_bare_id_upgrade()

    def test_repeated_ack_by_bare_id_keeps_seen_revision(self):
        self.set_gh(issue=[dict(gh_comment(1), updated_at=T1)])
        self.assertEqual(self.run_script("check", "--pr", PR).returncode, 1)
        self.assertEqual(self.run_script("ack", "--pr", PR).returncode, 0)
        self.assertEqual(self.run_script("ack", "--pr", PR, "--ids", "issue:1").returncode, 0)
        self.assertEqual(json.loads(self.state.read_text()), {"pr:" + PR: ["issue:1@" + T1]})
        acks = [row["acked_ids"] for row in self.log_rows() if row["command"] == "ack"]
        self.assertEqual(acks, [["pr:" + PR + ":issue:1@" + T1]] * 2)
        self.set_gh(issue=[dict(gh_comment(1, body="edited"), updated_at=T2)])
        result = self.run_script("check", "--pr", PR)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("edited", result.stdout)

    def test_replayed_older_revision_ack_does_not_downgrade_seen(self):
        older, newer = "2026-01-02T09:30:00Z", "2026-01-03T09:30:00Z"
        self.set_gh(issue=[dict(gh_comment(1), updated_at=newer)])
        self.assertEqual(self.run_script("check", "--pr", PR).returncode, 1)
        self.assertEqual(self.run_script("ack", "--pr", PR).returncode, 0)
        self.assertEqual(self.run_script("ack", "--pr", PR, "--ids", "issue:1@" + older).returncode, 0)
        self.assertEqual(json.loads(self.state.read_text()), {"pr:" + PR: ["issue:1@" + newer]})
        self.assertEqual(self.log_rows()[-1]["acked_ids"], ["pr:" + PR + ":issue:1@" + older], "the log names the revision the caller acked")
        self.assertEqual(self.run_script("check", "--pr", PR).returncode, 0)

    def test_ack_clears_a_comment_whose_saved_entry_has_text_where_the_time_goes(self):
        self.state.parent.mkdir(parents=True, exist_ok=True)
        self.state.write_text(json.dumps({"pr:" + PR: ["issue:1@oops"]}))
        self.set_gh(issue=[gh_comment(1)])
        self.assertEqual(self.run_script("check", "--pr", PR).returncode, 1)
        self.assertEqual(self.run_script("ack", "--pr", PR, "--ids", "issue:1@" + CREATED).returncode, 0)
        self.assertEqual(self.run_script("check", "--pr", PR).returncode, 0)

    def test_ack_refuses_a_revision_that_is_not_a_github_time(self):
        self.set_gh(issue=[gh_comment(11)])
        self.assertEqual(self.run_script("check", "--pr", PR).returncode, 1)
        before = self.state.read_text()
        for bad in ("private note", "", "2026-13-01T09:30:00Z", "2026-1-2T9:30:00Z", CREATED + "@private note"):
            with self.subTest(revision=bad):
                result = self.run_script("ack", "--pr", PR, "--ids", "issue:12,issue:11@" + bad)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("GitHub time", result.stderr)
                self.assertEqual(self.state.read_text(), before)
                self.assertNotIn("private note", result.stderr + self.log.read_text())
        self.assertNotIn("private note", self.state.read_text())
        later = "2099-01-02T09:30:00Z"
        self.set_gh(issue=[dict(gh_comment(11), updated_at=later)])
        self.assertEqual(self.run_script("check", "--pr", PR).returncode, 1)
        self.assertEqual(self.run_script("ack", "--pr", PR, "--ids", "issue:11@" + later).returncode, 0)
        self.assertEqual(self.run_script("check", "--pr", PR).returncode, 0)

    def test_ack_on_a_pull_request_refuses_text_that_is_not_an_id_and_saves_and_logs_none_of_it(self):
        self.set_gh(issue=[gh_comment(11)])
        self.assertEqual(self.run_script("check", "--pr", PR).returncode, 1)
        before = self.state.read_text()
        for bad in ("private note", "private-note", "issue:private-note", "issue:", "11", "issue:11 private note", "note:11", "issue:1\u0661"):
            for ids in (bad, "issue:11," + bad):
                with self.subTest(ids=ids):
                    result = self.run_script("ack", "--pr", PR, "--ids", ids)
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertIn("--ids", result.stderr)
                    self.assertEqual(self.state.read_text(), before)
                    self.assertNotRegex(result.stderr + self.log.read_text(), "private.note")
                    self.assertNotIn("acked_ids", self.log_rows()[-1])

    def test_a_bad_target_is_named_but_its_text_is_not_logged(self):
        for flag, bad in (("--pr", "private note"), ("--pr", "private-note/..#1"), ("--pr", ""), ("--shartifact", "private note"), ("--shartifact", "")):
            for command in ("check", "ack"):
                with self.subTest(flag=flag, bad=bad, command=command):
                    result = self.run_script(command, flag, bad)
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertIn("comment-sync: %s " % flag, result.stderr)
                    row = self.log_rows()[-1]
                    self.assertEqual((row["target"], row["error"]), (flag[2:] + ":(invalid)", result.stderr[len("comment-sync: "):].strip()))
        self.assertNotRegex(self.log.read_text(), "private.note")
        self.assertFalse(self.state.exists())

    def test_an_id_or_time_that_is_not_in_the_usual_form_is_a_failed_read(self):
        self.set_gh(issue=[dict(gh_comment(11), updated_at="private note")])
        self.assertEqual(self.run_script("check", "--pr", PR).returncode, 3)
        self.assertFalse(self.state.exists())
        self.assertNotIn("private note", self.log.read_text())

    def test_the_log_tells_an_edited_unread_comment_from_the_first_version(self):
        for revision in (T1, T2):
            self.set_gh(issue=[dict(gh_comment(1), updated_at=revision)])
            self.assertEqual(self.run_script("check", "--pr", PR).returncode, 1)
        self.assertEqual([row["unread_ids"] for row in self.log_rows()], [["pr:%s:issue:1@%s" % (PR, r)] for r in (T1, T2)])

    def test_stale_pending_cannot_downgrade_newer_seen_revision(self):
        self.state.parent.mkdir(parents=True)
        for args in (["ack", "--pr", PR], ["ack", "--pr", PR, "--ids", "issue:1"]):
            with self.subTest(args=args):
                self.state.write_text(json.dumps({"pr:" + PR: ["issue:1@" + T2], "pending:pr:" + PR: ["issue:1@" + T1]}))
                self.assertEqual(self.run_script(*args).returncode, 0)
                self.assertEqual(json.loads(self.state.read_text()), {"pr:" + PR: ["issue:1@" + T2]})

    def check_bare_id_upgrade(self):
        self.set_gh(issue=[dict(gh_comment(1), updated_at=CREATED)])
        self.assertEqual(self.run_script("check", "--pr", PR).returncode, 0)
        self.assertEqual(json.loads(self.state.read_text()), {"pr:" + PR: ["issue:1@" + CREATED], "pending:pr:" + PR: ["issue:1@" + CREATED]})
        self.set_gh(issue=[dict(gh_comment(1, body="edited"), updated_at=T2)])
        result = self.run_script("check", "--pr", PR)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("edited", result.stdout)

    def test_legacy_seen_id_suppresses_only_the_existing_comment(self):
        self.state.parent.mkdir(parents=True)
        self.state.write_text(json.dumps({"pr:" + PR: ["issue:11"]}))
        self.set_gh(issue=[gh_comment(11), gh_comment(13)])
        result = self.run_script("check", "--pr", PR)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn("issue:11", result.stdout)
        self.assertIn("issue:13", result.stdout)
        self.assertEqual(self.run_script("ack", "--pr", PR).returncode, 0)
        self.assertEqual(json.loads(self.state.read_text()), {"pr:" + PR: ["issue:11@" + CREATED, "issue:13@" + CREATED]})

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
        self.assertEqual(state, {"pr:" + PR: ["issue:11@" + CREATED, "review:12@" + CREATED]})
        self.assertEqual([p.name for p in self.state.parent.iterdir()], [self.state.name], "no temporary file is left behind")
        self.assertNotIn("rename", self.state.read_text())
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.state.read_text(), json.dumps(state, indent=1, sort_keys=True) + "\n")

    def test_empty_filter_and_unicode_spaces(self):
        self.set_gh(issue=[gh_comment(1, body="Please\u202fstop.\u2007Now.")])
        result = self.run_script("check", "--pr", PR, "--from=")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Please stop. Now.", result.stdout)

    def test_review_page_trailing_data_is_a_failed_read(self):
        data = json.loads(self.gh_data.read_text())
        page = {"nodes": [], "pageInfo": {"hasNextPage": False}}
        data["graphql"] = json.dumps({"data": {"repository": {"pullRequest": {"reviews": page}}}}) + "{}"
        self.gh_data.write_text(json.dumps(data))
        self.assertEqual(self.run_script("check", "--pr", PR).returncode, 3)
        self.assertFalse(self.state.exists())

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
        self.assertEqual(json.loads(self.state.read_text()), {"pr:" + PR: ["issue:1@" + CREATED, "issue:2@" + CREATED]})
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
        self.assertEqual(json.loads(self.state.read_text()), {"pr:" + PR: ["issue:1@" + CREATED], "pending:pr:" + PR: ["issue:2@" + CREATED]})
        self.assertEqual(self.log_rows()[-1]["acked_ids"], ["pr:" + PR + ":issue:1@" + CREATED])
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

    def test_shartifact_keeps_bare_id_tokens(self):
        comment = {"id": "o1", "author": "you", "body": SECRET_BODY, "created_at": "t1"}
        self.server.comments["/api/artifacts/page/comments"] = [comment]
        self.assertEqual(self.run_script("check", "--shartifact", "page").returncode, 1)
        self.assertEqual(self.run_script("ack", "--shartifact", "page").returncode, 0)
        self.assertEqual(json.loads(self.state.read_text()), {"shartifact:page": ["o1"]})
        comment.update(body="revised", updated_at="t2")
        self.assertEqual(self.run_script("check", "--shartifact", "page").returncode, 0)

    def test_shartifact_id_with_an_at_sign_is_one_whole_id(self):
        ids = ["o1", "o1@local", "o1@other"]
        self.server.comments["/api/artifacts/page/comments"] = [{"id": i, "author": "you", "body": "hello", "created_at": "t1"} for i in ids]
        self.assertEqual(self.run_script("check", "--shartifact", "page").returncode, 1)
        result = self.run_script("ack", "--shartifact", "page", "--ids", "o1@local")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(self.state.read_text()), {"shartifact:page": ["o1@local"], "pending:shartifact:page": ["o1", "o1@other"]})
        self.assertIn("2 unread", self.run_script("check", "--shartifact", "page").stdout)
        self.assertEqual(self.run_script("ack", "--shartifact", "page").returncode, 0)
        self.assertEqual((json.loads(self.state.read_text()), self.log_rows()[-1]["seen"]), ({"shartifact:page": ids}, 3))
        self.assertEqual(self.run_script("check", "--shartifact", "page").returncode, 0)

    def test_a_shartifact_id_of_any_form_is_shown_and_acked_but_not_logged_as_text(self):
        self.server.comments["/api/artifacts/page/comments"] = [{"id": i, "author": "you", "body": "hello", "created_at": "t1"} for i in ("private note", "o1")]
        for ids in ([], ["--ids", "private note,o1"]):
            with self.subTest(ids=ids):
                self.state.unlink(missing_ok=True)
                self.assertIn("private note", self.run_script("check", "--shartifact", "page").stdout)
                self.assertEqual(self.run_script("ack", "--shartifact", "page", *ids).returncode, 0)
                self.assertEqual(json.loads(self.state.read_text()), {"shartifact:page": ["o1", "private note"]})
                self.assertEqual(self.run_script("check", "--shartifact", "page").returncode, 0)
        self.assertEqual(self.log_rows()[1]["acked_ids"], ["shartifact:page:o1", "(not logged)"])
        self.assertNotIn("private note", self.log.read_text())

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
        self.set_gh(issue=[gh_comment(11)])
        r = self.run_script("check", "--pr", PR, FAKE_GH_HANG="1", COMMENT_SYNC_CALL_TIMEOUT_S="2")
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
                               "--env", "FAKE_GH_DATA=" + str(self.gh_data), "--", *COMMAND, "check", "--pr", PR],
                              capture_output=True, text=True, timeout=120, env=dict(env, XDG_STATE_HOME=str(self.dir / "probe-state")))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("PASS", done.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
