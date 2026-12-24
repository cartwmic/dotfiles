"""Pure policy tests and real CLI journeys with scripted external commands."""
import json
import os
import re
import runpy
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "dot_local/bin/executable_pr-thread-reply"
sys.path.insert(0, str(ROOT / "tests/support"))
import inproc  # noqa: E402
PROBE = ROOT / "dot_local/share/agent-harness/bin/executable_log-probe"
reply = SimpleNamespace(**runpy.run_path(str(SCRIPT)))
BASE = ["--repo", "octo/demo", "--pr", "7"]
BODY = ["--body-file", "-"]
THREAD = ["--thread-id", "T"]
HEADER = "> [!NOTE]\n> 🤖 Agent-assisted reply for @Moon\n\n"
TEXT = "Sentinel private comment 21345"
URL = "https://github.com/octo/demo/pull/7#discussion_r91"


class Rules(unittest.TestCase):
    def test_exact_header_and_separator(self):
        for body in [TEXT, HEADER + TEXT, "\r\n\n" + (HEADER + TEXT).replace("\n", "\r\n"),
                     HEADER.rstrip() + "\n" + TEXT, HEADER + "\n\n" + TEXT,
                     HEADER.replace("Moon", "moon") + TEXT,
                     HEADER + HEADER + TEXT, HEADER + HEADER.replace("Moon", "moon") + TEXT]:
            self.assertEqual(reply.assemble(body, "Moon"), HEADER + TEXT)
        for other in ["Sun", "Moonbeam", "Moon extra"]:
            body = HEADER.replace("Moon", other) + TEXT
            self.assertEqual(reply.assemble(body, "Moon"), HEADER + body)

    def test_header_alone_is_empty(self):
        for body in (HEADER.rstrip(), HEADER.rstrip() + "\n", HEADER + " \t", HEADER + HEADER.rstrip()):
            with self.assertRaises(reply.Stop) as error:
                reply.assemble(body, "Moon")
            self.assertEqual(error.exception.reason, "empty-body")

    def test_viewer_cache_key_tracks_tokens_host_and_config(self):
        base_env = {"GH_HOST": "github.com", "GH_CONFIG_DIR": "/cfg/a", "XDG_CONFIG_HOME": "/xdg/a"}
        base_key = reply.viewer_cache_key(base_env, "/bin/gh", hosts_signature=(1, 10))
        for name in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"):
            changed = dict(base_env, **{name: "secret-test-value"})
            key = reply.viewer_cache_key(changed, "/bin/gh", hosts_signature=(1, 10))
            self.assertNotEqual(key, base_key, name)
            self.assertNotIn("secret-test-value", key)
        self.assertNotEqual(reply.viewer_cache_key(dict(base_env, GH_HOST="other.test"), "/bin/gh", hosts_signature=(1, 10)), base_key)
        self.assertNotEqual(reply.viewer_cache_key(dict(base_env, GH_CONFIG_DIR="/cfg/b"), "/bin/gh", hosts_signature=(1, 10)), base_key)
        self.assertNotEqual(reply.viewer_cache_key(dict(base_env, XDG_CONFIG_HOME="/xdg/b"), "/bin/gh", hosts_signature=(1, 10)), base_key)
        self.assertNotEqual(reply.viewer_cache_key(base_env, "/other/gh", hosts_signature=(1, 10)), base_key)
        self.assertNotEqual(reply.viewer_cache_key(base_env, "/bin/gh", hosts_signature=(2, 10)), base_key)

    def test_only_usable_cache_entries_are_kept(self):
        key, good = "a" * 64, {"login": "Moon", "timestamp": 5}
        self.assertEqual(reply.clean_cache({key: good}), {key: good})
        for bad in ({"planted words": good}, {"b" * 63: good}, {"b" * 64: "planted"}, {"b" * 64: dict(good, login="planted words")},
                    {"b" * 64: dict(good, timestamp="planted")}, {"b" * 64: dict(good, timestamp=-1)}, {"b" * 64: dict(good, note="planted")}):
            with self.subTest(bad=bad):
                self.assertEqual(reply.clean_cache({key: good, **bad}), {key: good})

    def test_matching_parent_for_api_fallback_receipts(self):
        for mode, key, kind in (("comment", "issue_url", "issues"), ("inline", "pull_request_url", "pulls"),
                                ("reply", "pull_request_url", "pulls")):
            good = {key: f"https://api.github.com/repos/octo/demo/{kind}/7"}
            self.assertTrue(reply.has_matching_parent(good, "Octo/Demo", 7, mode, host="github.com"))
            self.assertTrue(reply.has_matching_parent(
                {key: f"https://enterprise.test/api/v3/repos/octo/demo/{kind}/7"}, "octo/demo", 7, mode, host="enterprise.test"))
            for bad in ({}, {key: f"https://api.github.com/repos/octo/demo/{kind}/8"},
                        {key: f"https://api.github.com/repos/octo/other/{kind}/7"},
                        {key: f"https://evil.example/repos/octo/demo/{kind}/7"}):
                self.assertFalse(reply.has_matching_parent(bad, "octo/demo", 7, mode, host="github.com"), bad)

    def test_only_line_endings_and_final_newlines_can_differ(self):
        self.assertTrue(reply.matches("a\nb\n", "a\r\nb"))
        for stored in [None, "a b", " a\nb", "a\nb ", "a\nbc"]:
            self.assertFalse(reply.matches("a\nb\n", stored))

    def test_only_complete_nonempty_bot_and_viewer_threads(self):
        safe = [{"author": a} for a in [{"__typename": "Bot"}, {"login": "robot[bot]"}, {"login": "mOOn"}]]
        self.assertIsNone(reply.unsafe_reason(safe, "Moon", True))
        self.assertTrue(reply.unsafe_reason(safe, "Moon", False))
        self.assertTrue(reply.unsafe_reason([], "Moon", True))
        for bad in [{}, {"author": None}, {"author": {}}, {"author": {"login": "sun"}}]:
            self.assertEqual(reply.unsafe_reason([bad, *safe], "Moon", True), "not a bot thread")
            self.assertTrue(reply.unsafe_reason([*safe, bad], "Moon", True))
        self.assertIsNone(reply.unsafe_reason(safe[1:], "Moon", True))
        viewer = {"author": {"login": "Moon", "__typename": "User"}}
        for comments in ([viewer], [viewer, *safe]):
            self.assertEqual(reply.unsafe_reason(comments, "Moon", True), "not a bot thread")

    def test_a_comment_is_found_by_its_number_only(self):
        comments = [{"fullDatabaseId": "3000000000"}, {"fullDatabaseId": "91"}, {}]
        for comment_id, found in ((91, True), ("91", True), (9, False), (None, False)):
            self.assertEqual(reply.has_comment(comments[:2], comment_id), found)
        self.assertFalse(reply.has_comment([], 91))
        self.assertFalse(reply.has_comment(comments[2:], 91))

    def test_receipt_url_matches_target_and_mode(self):
        for mode in ("comment", "inline", "reply"):
            web = URL.replace("discussion_r", "issuecomment-") if mode == "comment" else URL
            kind = "issues" if mode == "comment" else "pulls"
            api = f"/repos/octo/demo/{kind}/comments/91"
            for url, host in ((web, "github.com"), ("https://api.github.com" + api, "github.com"),
                              ("http://internal/api/v3" + api, "internal")):
                self.assertTrue(reply.valid_receipt_url(url, "Octo/Demo", 7, 91, mode, host=host), url)
                self.assertFalse(reply.valid_receipt_url(url, "Octo/Demo", 7, 91, mode, host="other.example"), url)
                self.assertFalse(reply.valid_receipt_url(url, "octo/other", 7, 91, mode, host=host), url)
                self.assertFalse(reply.valid_receipt_url(url, "octo/demo", 7, 92, mode, host=host), url)
                other = "inline" if mode == "comment" else "comment"
                self.assertFalse(reply.valid_receipt_url(url, "octo/demo", 7, 91, other, host=host), url)
        for url in ("not a URL", URL.replace("/7", "/8"), URL.replace("https", "ftp"),
                    URL.replace("github.com", ""), "https://[broken", None):
            self.assertFalse(reply.valid_receipt_url(url, "octo/demo", 7, 91, "reply", host="github.com"), url)

    def test_receipt_url_refuses_a_port_login_or_query_that_was_not_expected(self):
        api = "https://api.github.com/repos/octo/demo/pulls/comments/91"
        for good in (URL, api):
            for old, new in (("github.com/", "github.com:bad/"), ("github.com/", "github.com:8443/"),
                             ("github.com/", "github.com:/"), ("https://", "https://user:pw@"),
                             ("https://", "https://user@"), ("/7#", "/7?x=1#"), ("/7#", "/7?#"),
                             ("comments/91", "comments/91?x=1")):
                bad = good.replace(old, new)
                if bad != good:
                    self.assertFalse(reply.valid_receipt_url(bad, "octo/demo", 7, 91, "reply", host="github.com"), bad)
        for url, host, valid in (
                (URL.replace(".com/", ".com:443/"), "github.com", True),
                (URL, "github.com:443", True),
                (URL.replace("github.com", "ghe.test:8443"), "ghe.test:8443", True),
                (URL.replace("github.com", "ghe.test"), "ghe.test:8443", False),
                (URL.replace("github.com", "ghe.test:8444"), "ghe.test:8443", False),
                *((good.replace("github.com", odd), odd.removeprefix("api."), False)  # both sides hold it, and it still must not match
                  for good in (URL, api) for odd in ("user:pw@github.com", "user@github.com", "github.com:bad", "github.com:99999", "github.com:", "github.com;planted", "github.com,planted", "github..com"))):
            self.assertEqual(reply.valid_receipt_url(url, "octo/demo", 7, 91, "reply", host=host), valid, (url, host))
        for url in ("https://api.github.com:8443/repos/octo/demo/pulls/7", "https://api.github.com/repos/octo/demo/pulls/7#words"):
            self.assertFalse(reply.has_matching_parent({"pull_request_url": url}, "octo/demo", 7, "reply", host="github.com"), url)

    def test_receipt_url_holds_no_text_beyond_the_link(self):
        api = "https://api.github.com/repos/octo/demo/pulls/comments/91"
        for bad in (api + "#some-words", api + "#", URL + "-some-words", URL + "#", "\n" + api, api + " ", URL.replace("discussion", "discus\nsion")):
            self.assertFalse(reply.valid_receipt_url(bad, "octo/demo", 7, 91, "reply", host="github.com"), bad)

    def test_modes_and_paths(self):
        for flags, mode, path in [
            ([], "comment", "issues/7/comments"),
            (["--path", "doc", "--line", "2"], "inline", "pulls/7/comments"),
            (THREAD, "reply", "pulls/7/comments/41/replies"),
        ]:
            args = reply.parse_args(BASE + BODY + flags)
            self.assertEqual(args.mode, mode)
            self.assertEqual(reply.post_path(args, "41"), "repos/octo/demo/" + path)
        self.assertEqual(reply.parse_args(BASE + THREAD + ["--resolve-only"]).mode, "resolve-only")

    def test_bad_arguments(self):
        bad = [["--repo", r] for r in [".", "./demo", "../demo", "x/.", "x/..", "one", "x/y/z", "x/a?"]]
        bad += [["--pr", "a"], ["--reply-to", "-5"], ["--path", "a"], ["--line", "2"],
                ["--resolve"], ["--resolve-only"], ["--no-header"], ["--thread-id", ""],
                [*THREAD, "--reply-to", "3"], [*THREAD, "--path", "a", "--line", "5"],
                ["--path", "a", "--line", "1", "--side", "UP"]]
        bad += [["--path", "a", "--line", n] for n in ("0", "-1", "1.2")]
        for args in [BASE, BASE + ["--resolve-only"], *(BASE + BODY + b for b in bad)]:
            with self.subTest(args=args), self.assertRaises(reply.Stop):
                reply.parse_args(args)

    def test_each_argument_refusal_has_its_own_code_and_names_the_argument(self):
        found = dict(repo="octo/demo", pr=7)
        inline = ["--path", "a", "--line", "1"]
        for args, code, names, known in (
                ([], "missing-repo", "--repo", {}), (["--repo", "x y"], "bad-repo", "--repo", {}),
                (BASE[:2], "missing-pr", "--pr", dict(repo="octo/demo")), ([*BASE[:2], "--pr", "x y"], "bad-pr", "--pr", dict(repo="octo/demo")),
                (["--repo"], "bad-repo", "--repo", {}), ([*BASE, "--pr"], "bad-pr", "--pr", dict(repo="octo/demo")),
                *(([*BASE, "--" + flag], "bad-" + flag, "--" + flag, found) for flag in ("body-file", "path", "line", "side", "commit-id", "reply-to", "thread-id", "caller")),
                *(([*BASE, "--%s=x" % flag], "bad-" + flag, "--" + flag, found) for flag in ("resolve", "resolve-only", "dry-run")),
                ([*BASE, *BODY, "--extra"], "unknown-argument", "--extra", found), ([*BASE, *BODY, "x y"], "unknown-argument", "arguments", found),
                ([*BASE, *BODY, "--reply-to", "x y"], "bad-reply-to", "--reply-to", found), ([*BASE, *BODY, "--line", "x y"], "bad-line", "--line", found),
                ([*BASE, *BODY, "--caller", "x y"], "bad-caller", "--caller", found), ([*BASE, *BODY, "--thread-id", "x y"], "bad-thread-id", "--thread-id", found),
                ([*BASE, *BODY, *inline, "--commit-id", "x y"], "bad-commit-id", "--commit-id", found),
                ([*BASE, *BODY, *THREAD, "--reply-to", "3"], "two-reply-targets", "--reply-to", found),
                ([*BASE, *BODY, "--path", "a"], "bad-inline-target", "--line", found), ([*BASE, *BODY, *inline, "--side", "x y"], "bad-side", "--side", found),
                ([*BASE, "--resolve-only"], "bad-resolve-only", "--resolve-only", found),
                (BASE, "missing-body-file", "--body-file", dict(found, mode="comment")), ([*BASE, *inline], "missing-body-file", "--body-file", dict(found, mode="inline")),
                ([*BASE, *BODY, "--resolve"], "resolve-without-thread", "--resolve", dict(found, mode="comment"))):
            record = {}
            with self.subTest(args=args):
                with self.assertRaises(reply.Stop) as error:
                    reply.parse_args(args, record)
                self.assertEqual((error.exception.reason, error.exception.code, record), (code, 2, known))
                self.assertIn(names, str(error.exception))

    def test_the_log_check_covers_every_field(self):
        good = dict(action_id=str(uuid.uuid4()), utc="2026-12-03T01:02:03Z", duration_ms=1, exit=0, outcome="posted", error_code="bad-caller", repo="octo/demo", pr=7,
                    mode="reply", caller="review", viewer="robot[bot]", reply_to="3", thread_id="T", root_id="4", path="docs/a b", line=1, side="LEFT", commit_id="abcd",
                    posted_id=91, posted_url=URL, resolve_skipped_reason="empty thread", comment_count=0, verified=True, resolved=False, partial=False,
                    resolve_requested=False, dry_run=False)
        self.assertEqual(set(good), set(reply.FIELDS))
        self.assertEqual(reply.clean_record(dict(good, extra="planted words")), good)
        for name in set(good) - {"path"}:
            with self.subTest(name):
                self.assertIsNone(reply.clean_record({**good, name: "planted words"})[name])
        self.assertIsNone(reply.clean_record(dict(good, posted_id=None))["path"])
        bot = {"author": {"__typename": "Bot"}}
        for comments, complete in (([], True), ([], False), ([{}], True), ([bot, {}], True), ([bot, {"author": {"login": "sun"}}], True)):
            reason = reply.unsafe_reason(comments, "Moon", complete)
            self.assertEqual(reply.clean_record(dict(good, resolve_skipped_reason=reason))["resolve_skipped_reason"], reason)


# The two connections have independent cursors. The second snapshot may
# change after the POST. Record the external commands in a scratch directory.
BACKEND = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
sys.path.insert(0, "@SUPPORT@")
from graphql_fields import answer, page_cursor

env = os.environ
trace = Path(env["TRACE"])
args = sys.argv[1:]
case = env.get("CASE")
posted = trace.with_suffix(".posted")
event = {"args": args}

def emit(kind, data=None, code=0):
    with trace.open("a") as f:
        print(json.dumps(dict(event, kind=kind)), file=f)
    if data is not None:
        print(data if isinstance(data, str) else json.dumps(data))
    sys.exit(code)

if Path(sys.argv[0]).name == "public-text-check":
    path = Path(args[args.index("--file") + 1].split("=", 1)[1])
    event.update(body=path.read_text(), mode=path.stat().st_mode & 0o777, path=str(path))
    emit("check", "checker output", int(env.get("CHECK", 0)))

assert args[0] == "api"
if args[1:] == ["user", "--jq", ".login"]:
    emit("viewer", env["LOGIN"], int(case == "auth"))
if args[1:] == ["user", "--jq", ".html_url"]:
    emit("host", env.get("ACCOUNT_URL", "https://github.com/Moon"))
if args[1:] == ["repos/octo/demo/pulls/7", "--jq", ".number"]:
    emit("pr", "7", int(case == "ordinary-issue"))
if args[1:] == ["repos/octo/demo/pulls/7", "--jq", ".head.sha"]:
    emit("head", env.get("HEAD_SHA", "abcd1234"))
fields = dict(args[i+1].split("=", 1) for i, flag in enumerate(args) if flag in ("-f", "-F"))
if args[1] == "graphql":
    query = fields["query"]
    if "resolveReviewThread" in query:
        assert "T" in fields.values()
        emit("resolve", answer(query, {"resolveReviewThread":{"thread":{"isResolved":True}}}),
             int(case == "mutation"))
    lookup = "reviewThreads" in query
    paged_by = page_cursor(query, "reviewThreads" if lookup else "comments")
    assert paged_by
    cursor = fields.get(paged_by)
    if lookup:
        if not cursor:
            page = {"nodes":[], "pageInfo":{"hasNextPage":True, "endCursor":"more-threads"}}
            emit("threads", answer(query, {"repository":{"pullRequest":{"reviewThreads":page}}}))
        assert cursor == "more-threads"
        cursor = None
    else:
        assert "T" in fields.values()
    if posted.exists() and case == "reread":
        emit("read", code=1)
    if case in ("null-node", "empty-node"):
        emit("read", {"data":{"node":None if case == "null-node" else {}}})
    n = int(env.get("COUNT", "25"))
    reply_shown = posted.exists() and case not in ("reply-not-seen", "late-reply-not-seen")
    n += reply_shown
    size = int(env.get("PAGE_SIZE", "100"))
    start = int(cursor or 0)
    end = min(start + size, n)
    nodes = []
    for i in range(start, end):
        author = {"login":"moon"} if i % 2 else {"login":"robot","__typename":"Bot"}
        if (case == "human" or (case in ("late", "late-reply-not-seen") and posted.exists())
                or (case == "gone" and not posted.exists())) and i == 1:
            author = {"login":"human"}
        if case == "human-past-20" and i == 21:
            author = {"login":"human"}
        if case == "ghost" and i == 0:
            author = None
        if case == "viewer-only":
            author = {"login":"Moon", "__typename":"User"}
        if reply_shown and i == n - 1:
            nodes.append({"fullDatabaseId":"91", "author":{"login":env["LOGIN"], "__typename":"User"}})
            continue
        nodes.append({"fullDatabaseId":str(3000000000+i), "author":author})
    info = {"hasNextPage":end<n, "endCursor":str(end)}
    if case == "incomplete":
        info = {"hasNextPage":True, "endCursor":None}
    thread = {"id":env.get("THREAD", "T"), "pullRequest":{"number":8 if case=="wrong" else 7},
              "repository":{"nameWithOwner":"octo/demo"},
              "comments":{"nodes":nodes, "totalCount":n + (case == "miscount"), "pageInfo":info}}
    event["start"] = start
    if lookup:
        page = {"nodes":[thread], "pageInfo":{"hasNextPage":False}}
        emit("threads", answer(query, {"repository":{"pullRequest":{"reviewThreads":page}}}))
    emit("read", answer(query, {"node":thread}))
if "POST" in args:
    index = next(i for i, arg in enumerate(args) if arg.startswith("body=@"))
    assert args[index-1] == "-F"
    path = Path(args[index][6:])
    body = path.read_text()
    event.update(body=body, path=str(path))
    posted.write_text(body)
    if case == "post-error":
        event["kind"] = "post"
        with open(env["TRACE"], "a") as handle:
            handle.write(json.dumps(event) + "\n")
        sys.exit("HTTP 502: planted answer")
    if case == "empty-receipt":
        emit("post", {})
    if case == "empty-stdout":
        event["kind"] = "post"
        with open(env["TRACE"], "a") as handle:
            handle.write(json.dumps(event) + "\n")
        sys.exit(0)
    if case == "list-receipt":
        emit("post", [])
    fragment = "issuecomment-91" if "/issues/" in args[3] else "discussion_r91"
    host = env.get("GH_HOST") or "github.com"
    result = {"id":91, "html_url":env.get("RECEIPT_URL", f"https://{host}/octo/demo/pull/7#" + fragment)}
    if case not in ("mismatch", "mismatch-id", "fallback", "fallback-no-parent", "fallback-wrong-parent"):
        result["body"] = body.replace("\n", "\r\n") + "\r\n"
    if case == "no-url":
        del result["html_url"]
    if case in ("fallback", "fallback-no-parent", "fallback-wrong-parent"):
        del result["html_url"]
        result["url"] = "https://enterprise.test/api/v3/repos/octo/demo/issues/comments/91"
        if case == "fallback":
            result["issue_url"] = "https://enterprise.test/api/v3/repos/octo/demo/issues/7"
        elif case == "fallback-wrong-parent":
            result["issue_url"] = "https://enterprise.test/api/v3/repos/octo/demo/issues/8"
    emit("post", result)
if any(p.endswith("/comments/91") for p in args):
    stored = {"id": 999 if case == "mismatch-id" else 91, "body": "wrong" if case == "mismatch" else posted.read_text()}
    if case == "fallback":
        stored["issue_url"] = "https://enterprise.test/api/v3/repos/octo/demo/issues/7"
    elif case == "fallback-wrong-parent":
        stored["issue_url"] = "https://enterprise.test/api/v3/repos/octo/demo/issues/8"
    emit("verify", stored)
emit("unexpected", code=2)
'''.replace("@SUPPORT@", str(ROOT / "tests/support"))


class Journeys(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.trace = self.root / "trace"
        self.log = self.root / "actions"
        self.cache = self.root / "cache"
        for name in ("gh", "public-text-check"):
            path = self.root / name
            path.write_text(BACKEND)
            path.chmod(0o755)
        self.env = dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ["PATH"], LOGIN="Moon",
                        TRACE=str(self.trace), GH_CONFIG_DIR=tmp.name, XDG_STATE_HOME=tmp.name, GH_HOST="github.com",
                        PR_THREAD_REPLY_LOG=str(self.log), PR_THREAD_REPLY_VIEWER_CACHE=str(self.cache),
                        PR_THREAD_REPLY_PUBLIC_CHECK_BIN="public-text-check", PR_THREAD_REPLY_GH_BIN="gh")
        for name in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"):
            self.env.pop(name, None)

    def invoke(self, *flags, code=0, body=TEXT, real=False, **env):
        self.trace.write_text("")
        self.trace.with_suffix(".posted").unlink(missing_ok=True)
        before = self.log.read_text() if self.log.exists() else ""
        full_env = dict(self.env, **env)
        if real:
            run = subprocess.run([SCRIPT, *BASE, *flags], input=body, text=True, capture_output=True,
                                 env=full_env, timeout=15)
        else:
            run = inproc.run_script(SCRIPT, *BASE, *flags, input=body, env=full_env)
        self.calls = [json.loads(line) for line in self.trace.read_text().splitlines()]
        self.kinds = [c["kind"] for c in self.calls]
        self.assertEqual(run.returncode, code, (run.stdout, run.stderr, self.kinds))
        self.stderr = run.stderr
        self.assertNotIn(TEXT, self.log.read_text())
        added = self.log.read_text()[len(before):].splitlines()
        self.assertEqual(len(added), 1)
        self.record = json.loads(added[0])
        self.assertEqual(self.record["exit"], code)
        self.assertEqual(uuid.UUID(self.record["action_id"]).version, 4)
        self.assertTrue(self.record["utc"].endswith("Z"))
        self.assertGreaterEqual(self.record["duration_ms"], 0)
        self.assertLessEqual(self.kinds.count("post"), 1)
        for c in self.calls:
            if "path" in c:
                self.assertFalse(Path(c["path"]).exists())
        summary = json.loads(run.stdout)
        for key in ("outcome", "posted_id", "posted_url", "verified", "resolved", "resolve_skipped_reason",
                    "partial", "viewer", "comment_count", "dry_run", "mode", "error_code", "repo", "pr",
                    "path", "line", "side", "commit_id"):
            self.assertEqual(summary[key], self.record[key])
        return summary

    def test_the_check_reads_the_list_of_private_words_that_the_session_names(self):
        (self.root / "public-text-check").write_text('#!/bin/sh\necho "list: $PUBLIC_TEXT_TERMS_FILE" >&2\nexit 1\n')
        self.invoke("--body-file", "-", code=1, real=True, PUBLIC_TEXT_TERMS_FILE="/mounted/terms")
        self.assertIn("list: /mounted/terms", self.stderr)

    def test_private_file_checked_then_posted_and_verified(self):
        source = self.root / "input"
        source.write_text(TEXT)
        result = self.invoke("--body-file", source, "--caller", "review", real=True)
        self.assertEqual(self.kinds, ["viewer", "check", "pr", "post"])
        _, check, _, post = self.calls
        self.assertEqual(check["mode"], 0o600)
        self.assertEqual(check["args"], ["--repo", "octo/demo", "--file", "comment="+check["path"], "--caller", "review"])
        self.assertEqual(check["body"], HEADER+TEXT)
        self.assertEqual(post["body"], check["body"])
        self.assertEqual(post["path"], check["path"])
        self.assertIn("repos/octo/demo/issues/7/comments", post["args"])
        self.assertTrue(result["verified"])
        self.assertEqual(result["outcome"], "posted")
        self.assertEqual(self.record["caller"], "review")
        self.assertIsNone(self.record["thread_id"])
        self.assertIsNone(self.record["root_id"])

    def test_top_level_comment_refuses_ordinary_issue(self):
        result = self.invoke(*BODY, CASE="ordinary-issue", code=2)
        self.assertEqual(result["error_code"], "pr-failed")
        self.assertNotIn("post", self.kinds)

    def test_inline_auto_head_and_explicit_left(self):
        self.invoke(*BODY, "--path", "docs/a b", "--line", "3")
        self.assertIn("head", self.kinds)
        for arg in ("repos/octo/demo/pulls/7/comments", "path=docs/a b", "line=3", "side=RIGHT", "commit_id=abcd1234"):
            self.assertIn(arg, self.calls[-1]["args"])
        self.assertEqual((self.record["path"], self.record["line"], self.record["side"], self.record["commit_id"]),
                         ("docs/a b", 3, "RIGHT", "abcd1234"))
        self.invoke(*BODY, "--path", "a", "--line", "1", "--side", "LEFT", "--commit-id", "1234")
        self.assertNotIn("head", self.kinds)
        self.assertIn("side=LEFT", self.calls[-1]["args"])
        self.assertIn("commit_id=1234", self.calls[-1]["args"])
        self.assertEqual((self.record["path"], self.record["line"], self.record["side"], self.record["commit_id"]),
                         ("a", 1, "LEFT", "1234"))

    def test_reply_by_root_or_thread(self):
        for flags in (["--reply-to", "3000000000"], THREAD):
            self.invoke(*BODY, *flags)
            self.assertIn("repos/octo/demo/pulls/7/comments/3000000000/replies", self.calls[-1]["args"])
            self.assertEqual(self.record["thread_id"], "T")
            self.assertEqual(self.record["root_id"], "3000000000")
            self.assertEqual(self.record["caller"], "pr-thread-reply")

    def test_failed_reply_lookup_logs_the_requested_comment(self):
        self.invoke(*BODY, "--reply-to", "3000000099", code=2)
        self.assertEqual(self.record["error_code"], "thread-missing")
        self.assertEqual(self.record["reply_to"], "3000000099")
        self.assertIsNone(self.record["thread_id"])
        self.assertNotIn("post", self.kinds)

    def test_cache_hit_expiry_and_corruption(self):
        hosts = self.root / "hosts.yml"
        hosts.write_text("github.com:\n  user: Moon\n")
        self.invoke(*BODY)
        self.invoke(*BODY)
        self.assertNotIn("viewer", self.kinds)
        hosts.write_text("github.com:\n  user: Starry\n")
        self.assertEqual(self.invoke(*BODY, LOGIN="Star")["viewer"], "Star")
        self.assertIn("viewer", self.kinds)
        xdg = self.root / "xdg"
        (xdg / "gh").mkdir(parents=True)
        xdg_hosts = xdg / "gh" / "hosts.yml"
        xdg_hosts.write_text("github.com:\n  user: Moon\n")
        xdg_env = dict(self.env, XDG_CONFIG_HOME=str(xdg))
        xdg_env.pop("GH_CONFIG_DIR", None)
        self.env = xdg_env
        self.assertEqual(self.invoke(*BODY, LOGIN="Moon")["viewer"], "Moon")
        self.assertIn("viewer", self.kinds)
        xdg_hosts.write_text("github.com:\n  user: Comet\n")
        self.assertEqual(self.invoke(*BODY, LOGIN="Comet")["viewer"], "Comet")
        self.assertIn("viewer", self.kinds)
        self.cache.write_text("broken")
        self.invoke(*BODY)
        self.assertIn("viewer", self.kinds)
        data = json.loads(self.cache.read_text())
        for item in data.values():
            item["timestamp"] = 0
        self.cache.write_text(json.dumps(data))
        self.invoke(*BODY)
        self.assertIn("viewer", self.kinds)

    def test_bad_input_and_authentication_fail_closed(self):
        self.invoke(code=2)
        self.invoke(*BODY, body="  \n", code=2)
        self.assertFalse(self.kinds)
        for env in (dict(CASE="auth"), dict(LOGIN="")):
            self.invoke(*BODY, code=2, **env)
            self.assertEqual(self.kinds, ["viewer"])

    def test_input_text_reaches_neither_the_log_nor_the_cache(self):
        words = "sentinel words"
        inline = ["--path", words, "--line", "1"]
        for flags, code in ((["--caller", words], "bad-caller"), (["--thread-id", words], "bad-thread-id"), (["--reply-to", words], "bad-reply-to"),
                            ([*inline, "--commit-id", words], "bad-commit-id"), ([*inline, "--side", words], "bad-side"),
                            (["--line", words], "bad-line"), ([words], "unknown-argument"), (["--repo", words], "bad-repo"), (["--pr", words], "bad-pr"),
                            (["--resolve=" + words], "bad-resolve"), (["--caller"], "bad-caller"), ([*inline, "--dry-run"], None)):
            with self.subTest(flags=flags):
                result = self.invoke(*BODY, *flags, code=2 if code else 0)
                self.assertEqual(result["error_code"], code)
                if code not in ("bad-repo", "bad-pr"):
                    self.assertEqual((result["repo"], result["pr"]), ("octo/demo", 7))
                self.assertNotIn(words, self.log.read_text())
        self.assertNotIn(words, self.cache.read_text())
        self.assertNotIn("post", self.kinds)

    def test_link_with_extra_text_reaches_neither_the_log_nor_the_cache(self):
        for url in ("https://api.github.com/repos/octo/demo/pulls/comments/91#sentinel-words", URL + "-sentinel-words"):
            with self.subTest(url=url):
                result = self.invoke(*BODY, *THREAD, RECEIPT_URL=url, code=3)
                self.assertEqual((result["error_code"], result["posted_id"], result["posted_url"]), ("invalid-receipt", 91, None))
                self.assertNotIn("sentinel-words", self.log.read_text() + self.cache.read_text())

    def test_words_from_github_settings_and_the_cache_reach_neither_the_log_nor_the_cache(self):
        words = "planted words"
        folder = self.root / words
        folder.mkdir()
        (folder / "gh").symlink_to(self.root / "gh")
        inline = ["--path", words, "--line", "1"]
        for name, flags, env, code, empty in (
                ("login", [], dict(LOGIN=words), 2, ["viewer"]), ("head", inline, dict(HEAD_SHA=words), 0, ["commit_id"]),
                ("thread", ["--reply-to", "3000000000"], dict(THREAD=words), 0, ["thread_id"]), ("link", [], dict(RECEIPT_URL=URL + words), 3, ["posted_url"]),
                ("config folder", [], dict(GH_CONFIG_DIR=str(folder)), 0, []), ("config home", [], dict(XDG_CONFIG_HOME=str(folder)), 0, []),
                ("gh path", [], dict(PR_THREAD_REPLY_GH_BIN=str(folder / "gh")), 0, []), ("host", [], dict(GH_HOST=words), 3, ["posted_url"])):
            with self.subTest(name):
                self.cache.unlink(missing_ok=True)
                self.log.unlink(missing_ok=True)
                self.invoke(*BODY, *flags, code=code, **env)
                self.assertEqual([self.record[field] for field in empty], [None] * len(empty))
                self.record["path"] = None  # an accepted path is kept on purpose
                self.assertNotIn("planted", json.dumps(self.record) + (self.cache.read_text() if self.cache.exists() else ""))

    def test_an_unusable_cache_entry_is_skipped_and_the_good_ones_stay(self):
        words = "planted words"
        self.invoke(*BODY)
        good = json.loads(self.cache.read_text())
        self.assertRegex(next(iter(good)), r"\A[0-9a-f]{64}\Z")
        entry = next(iter(good.values()))
        key = "0" * 64
        for bad in ({words: entry}, {key: dict(entry, login=words)}, {key: dict(entry, timestamp=words)}, {key: dict(entry, note=words)}, {key: words}):
            with self.subTest(bad=bad):
                self.cache.write_text(json.dumps({**good, **bad}))
                self.invoke(*BODY)
                self.assertNotIn("viewer", self.kinds, "the good entry is still used")
                self.assertIn("skipped 1 unusable login cache entries", self.stderr)
                self.invoke(*BODY, GH_CONFIG_DIR=str(self.root / "other"))
                saved = json.loads(self.cache.read_text())
                self.assertEqual((len(saved), {k: saved[k] for k in good}), (2, good))
                self.assertNotIn(words, self.cache.read_text() + self.stderr)
        for whole in ("broken " + words, "[]"):
            self.cache.write_text(whole)
            self.invoke(*BODY)
            self.assertIn("the login cache is not usable", self.stderr)
            self.assertNotIn(words, self.cache.read_text() + self.stderr)

    def test_a_caller_may_be_a_long_skill_path_or_hold_a_plus_sign(self):
        for caller in ("skill:" + "a-long-folder/" * 8 + "leaving-pr-comments", "ci/review+linux", "review@2.1"):
            self.invoke(*BODY, "--caller", caller, "--dry-run")
            self.assertEqual(self.record["caller"], caller)

    def test_help_output_describes_what_real_runs_return(self):
        shown = subprocess.run([SCRIPT, "--help"], text=True, capture_output=True, env=self.env).stdout
        table = shown.split("The summary always has every field below.")[1]
        described = {}
        for names, text in re.findall(r"^  (\w+(?:, \w+)*)  +(.*(?:\n {4,}.*)*)", table, re.M):
            described.update(dict.fromkeys(names.split(", "), " ".join(text.split())))
        posted = self.invoke(*BODY)
        self.assertEqual(set(described), set(posted))
        for outcome in ("posted", "posted-resolved", "posted-left-open", "resolved", "dry-run", "refused", "failed", "partial"):
            self.assertRegex(table, r"(?<![\w-])%s(?![\w-])" % outcome)
        no_parent = self.invoke(*BODY, CASE="fallback-no-parent", GH_HOST="enterprise.test", code=3)
        self.assertEqual((bool(no_parent["posted_url"]), no_parent["verified"]), (True, False))
        self.assertIn("filled on exit 3 when the pull request was not confirmed: verified tells", described["posted_url"])
        refused = self.invoke(*BODY, *THREAD, "--resolve", CASE="human", code=1)
        self.assertEqual((refused["thread_id"], refused["root_id"]), ("T", None))
        self.assertIn("null without a thread, and when the thread is refused", described["root_id"])
        for result in (posted, no_parent, refused, self.invoke(*BODY, CASE="no-url", code=3), self.invoke(*BODY, *THREAD, CASE="wrong", code=2)):
            for name, value in result.items():
                if value is None:
                    self.assertRegex(described[name], r"(?<!never )null", name)
        arguments = self.invoke(*BODY, "--line", "x", "--dry-run", "--caller", "review", code=2)
        self.assertIn("When the arguments are refused, only repo, pr and mode can be filled.", table)
        self.assertEqual({name for name, value in arguments.items() if value}, {"action_id", "utc", "duration_ms", "exit", "outcome", "error_code", "repo", "pr"} - ({"duration_ms"} if not arguments["duration_ms"] else set()))

    def test_header_without_comment_never_posts(self):
        result = self.invoke(*BODY, body=HEADER.rstrip() + "\n", code=2)
        self.assertEqual(result["error_code"], "empty-body")
        self.assertNotIn("post", self.kinds)

    def test_check_failure_never_posts(self):
        for env, code in [({"CHECK":"1"}, 1), ({"CHECK":"5"}, 2),
                          ({"PR_THREAD_REPLY_PUBLIC_CHECK_BIN":str(self.root / "absent")}, 2)]:
            result = self.invoke(*BODY, code=code, **env)
            self.assertEqual(result["outcome"], "refused" if code == 1 else "failed")
            self.assertNotIn("post", self.kinds)

    def test_resolve_refuses_an_ineligible_thread_before_posting(self):
        for case, count, reason in (("human", 25, "human participant"), ("gone", 25, "human participant"),
                                    ("ghost", 25, "not a bot thread"), ("viewer-only", 1, "not a bot thread"),
                                    ("empty", 0, "empty thread")):
            for dry_run in ([], ["--dry-run"]):
                with self.subTest(case=case, dry_run=dry_run):
                    result = self.invoke(*BODY, *THREAD, "--resolve", *dry_run, CASE=case, COUNT=str(count), code=1)
                    self.assertEqual(self.kinds[-1], "read")
                    self.assertNotIn("post", self.kinds)
                    self.assertEqual(result["outcome"], "refused")
                    self.assertEqual(result["error_code"], "ineligible")
                    self.assertEqual(result["resolve_skipped_reason"], reason)
                    self.assertEqual(result["comment_count"], count)
                    self.assertFalse(result["partial"])
                    self.assertIn(reason, self.stderr)
                    self.assertRegex(self.stderr, r"owner's approval of the exact text[^.]*without --resolve")

    def test_a_person_first_seen_past_the_20th_comment_stops_both_resolve_modes(self):
        for flags in ([*BODY, *THREAD, "--resolve"], [*THREAD, "--resolve-only"]):
            with self.subTest(flags=flags):
                result = self.invoke(*flags, CASE="human-past-20", COUNT="25", PAGE_SIZE="10", code=1)
                self.assertEqual([c["start"] for c in self.calls if "start" in c], [0, 10, 20])
                self.assertEqual(result["outcome"], "refused")
                self.assertEqual(result["resolve_skipped_reason"], "human participant")
                self.assertNotIn("post", self.kinds)
                self.assertNotIn("resolve", self.kinds)

    def test_a_thread_with_fewer_comments_than_github_counts_is_incomplete(self):
        for flags, code in (([*BODY, *THREAD, "--resolve"], 1), ([*THREAD, "--resolve-only"], 1), ([*BODY, "--reply-to", "3000000000"], 2)):
            with self.subTest(flags=flags):
                self.assertEqual(self.invoke(*flags, CASE="miscount", code=code)["error_code"], "incomplete")
                self.assertNotIn("post", self.kinds)
                self.assertNotIn("resolve", self.kinds)

    def test_participant_who_appears_after_the_post_keeps_thread_open(self):
        result = self.invoke(*BODY, *THREAD, "--resolve", CASE="late")
        self.assertEqual(result["comment_count"], 26)
        self.assertEqual(result["outcome"], "posted-left-open")
        self.assertIn("resolve skipped: " + result["resolve_skipped_reason"], self.stderr)
        self.assertEqual(self.kinds[-3:], ["read", "post", "read"])

    def test_a_thread_that_does_not_show_the_new_reply_stays_open(self):
        for case, reason in (("reply-not-seen", None), ("late-reply-not-seen", "human participant")):
            with self.subTest(case=case):
                result = self.invoke(*BODY, *THREAD, "--resolve", CASE=case, code=3)
                self.assertEqual((result["outcome"], result["error_code"], result["posted_id"], result["verified"], result["resolved"]),
                                 ("partial", "reply-not-seen", 91, True, False))
                self.assertEqual(result["resolve_skipped_reason"], reason)
                self.assertEqual(self.kinds[-3:], ["read", "post", "read"], "it neither posts again nor closes the thread")
                self.assertIn("DO NOT retry posting", self.stderr)
                self.assertIn("left open", self.stderr)

    def test_approved_reply_without_resolve_posts_on_a_human_thread(self):
        for case in ("human", "ghost", "viewer-only"):
            with self.subTest(case=case):
                result = self.invoke(*BODY, *THREAD, CASE=case)
                self.assertEqual(result["outcome"], "posted")
                self.assertEqual(self.kinds[-2:], ["read", "post"])

    def test_lookup_pages_both_connections_then_rechecks_all_before_resolving(self):
        result = self.invoke(*BODY, "--reply-to", "3000000012", "--resolve", COUNT="15", PAGE_SIZE="6")
        self.assertEqual(result["outcome"], "posted-resolved")
        self.assertTrue(result["resolved"])
        self.assertEqual(result["comment_count"], 16)
        self.assertEqual(self.kinds.count("threads"), 2)
        self.assertGreaterEqual(len([c for c in self.calls if "start" in c]), 4)
        self.assertEqual(self.kinds[-1], "resolve")
        post_index = self.kinds.index("post")
        self.assertIn("repos/octo/demo/pulls/7/comments/3000000000/replies", self.calls[post_index]["args"])
        self.assertGreaterEqual(self.kinds[post_index + 1:].count("read"), 2)

    def test_resolve_only(self):
        for case in ("human", "ghost", "incomplete"):
            for dry_run in ([], ["--dry-run"]):
                with self.subTest(case=case, dry_run=dry_run):
                    r = self.invoke(*THREAD, "--resolve-only", *dry_run, CASE=case, code=1)
                    self.assertEqual(r["outcome"], "refused")
                    self.assertIn("resolve skipped: " + r["resolve_skipped_reason"], self.stderr)
                    self.assertNotIn("resolve", self.kinds)
        r = self.invoke(*THREAD, "--resolve-only")
        self.assertEqual(r["outcome"], "resolved")
        self.assertEqual(self.kinds, ["read", "resolve"])
        self.assertEqual(self.record["root_id"], "3000000000")

    def test_viewer_only_thread_is_never_resolved(self):
        result = self.invoke(*THREAD, "--resolve-only", CASE="viewer-only", COUNT="1", code=1)
        self.assertEqual(result["resolve_skipped_reason"], "not a bot thread")
        self.assertEqual(result["outcome"], "refused")
        self.assertNotIn("resolve", self.kinds)

    def test_thread_must_belong_to_requested_pr(self):
        for case in ("wrong", "null-node", "empty-node"):
            with self.subTest(case=case):
                result = self.invoke(*THREAD, "--resolve-only", CASE=case, code=2)
                self.assertEqual(result["error_code"], "wrong-thread")
                self.assertEqual(self.record["thread_id"], "T")
                self.assertNotIn("resolve", self.kinds)

    def test_empty_or_invalid_receipt_is_partial(self):
        for env in (dict(CASE="empty-receipt"), dict(CASE="empty-stdout"), dict(CASE="list-receipt"),
                    dict(RECEIPT_URL="not a URL"), dict(RECEIPT_URL="https://evil.example/octo/demo/pull/7#discussion_r91"),
                    dict(RECEIPT_URL=URL.replace("/7", "/8")), dict(RECEIPT_URL=URL.replace("91", "92")),
                    dict(RECEIPT_URL=URL.replace("github.com", "github.com:bad"))):
            with self.subTest(env=env):
                result = self.invoke(*BODY, *THREAD, "--resolve", code=3, **env)
                expected = "post-failed" if env.get("CASE") in ("empty-stdout", "list-receipt") else ("missing-receipt" if "CASE" in env else "invalid-receipt")
                self.assertEqual(result["error_code"], expected)
                self.assertTrue(result["partial"])
                self.assertEqual(result["outcome"], "partial")
                self.assertTrue(result["resolve_requested"])
                self.assertIn("DO NOT retry posting", self.stderr)
                self.assertEqual(self.kinds[-1], "post")
                self.assertIsNone(result["posted_url"])

    def test_a_failed_post_says_to_look_on_github_first(self):
        result = self.invoke(*BODY, *THREAD, "--resolve", CASE="post-error", code=2)
        self.assertEqual((result["outcome"], result["error_code"], result["partial"], result["posted_url"]), ("failed", "post-failed", False, None))
        self.assertIn("Check GitHub before retrying, the comment may have been posted", self.stderr)
        self.assertEqual(self.kinds[-1], "post", "it neither posts again nor closes the thread")
        self.assertNotIn("planted", self.stderr + self.log.read_text())

    def test_partial_after_post_never_retries(self):
        for case in ("mutation", "reread", "mismatch", "mismatch-id", "no-url"):
            result = self.invoke(*BODY, *THREAD, "--resolve", CASE=case, code=3)
            self.assertTrue(result["partial"])
            self.assertEqual(result["outcome"], "partial")
            self.assertEqual(result["verified"], case in ("mutation", "reread"))
            for token in ("PARTIAL", "91", "DO NOT retry posting"):
                self.assertIn(token, self.stderr)
            if case != "no-url":
                self.assertIn(URL, self.stderr)
            self.assertEqual(self.kinds.count("post"), 1)
            if case in ("mismatch", "mismatch-id"):
                self.assertEqual(self.kinds[-2:], ["post", "verify"])
                self.assertIn("repos/octo/demo/pulls/comments/91", self.calls[-1]["args"])

    def test_readback_can_confirm_post(self):
        result = self.invoke(*BODY, CASE="fallback", GH_HOST="enterprise.test")
        self.assertTrue(result["verified"])
        self.assertFalse(result["resolve_requested"])
        self.assertEqual(self.kinds[-2:], ["post", "verify"])
        self.assertIn("repos/octo/demo/issues/comments/91", self.calls[-1]["args"])
        for case in ("fallback-no-parent", "fallback-wrong-parent"):
            with self.subTest(case=case):
                bad = self.invoke(*BODY, CASE=case, GH_HOST="enterprise.test", code=3)
                self.assertTrue(bad["partial"])
                self.assertEqual(bad["error_code"], "invalid-receipt")
                self.assertFalse(bad["verified"])
        api_in_html = self.invoke(*BODY, *THREAD, "--resolve", code=3,
                                  RECEIPT_URL="https://api.github.com/repos/octo/demo/pulls/comments/91")
        self.assertTrue(api_in_html["partial"])
        self.assertEqual(api_in_html["error_code"], "invalid-receipt")
        self.assertFalse(api_in_html["resolved"])
        self.assertNotIn("resolve", self.kinds)

    def test_without_a_host_setting_the_link_must_be_on_the_host_of_ghs_own_account(self):
        """`gh` uses its only login when GH_HOST is unset. That can be an Enterprise host."""
        link = URL.replace("github.com", "enterprise.test")
        enterprise = dict(GH_HOST="", ACCOUNT_URL="https://enterprise.test/Moon")
        done = self.invoke(*BODY, *THREAD, "--resolve", RECEIPT_URL=link, **enterprise)
        self.assertEqual((done["posted_url"], done["verified"], done["resolved"]), (link, True, True))
        self.assertLess(self.kinds.index("host"), self.kinds.index("post"))
        self.assertTrue(self.invoke(*BODY, CASE="fallback", **enterprise)["verified"])
        self.assertTrue(self.invoke(*BODY, GH_HOST="")["verified"])
        for env in (dict(enterprise), dict(GH_HOST="", RECEIPT_URL=link)):
            wrong = self.invoke(*BODY, *THREAD, "--resolve", code=3, **env)
            self.assertEqual((wrong["error_code"], wrong["posted_url"]), ("invalid-receipt", None))
            self.assertNotIn("resolve", self.kinds)
        self.assertEqual(self.invoke(*BODY, GH_HOST="", ACCOUNT_URL="planted words", code=2)["error_code"], "host-missing")
        self.assertNotIn("post", self.kinds)
        self.assertNotIn("planted", self.log.read_text() + self.stderr)

    def test_extra_text_in_the_host_setting_never_reaches_the_log(self):
        for host in ("user:planted-words@github.com", "github.com;planted-words"):
            result = self.invoke(*BODY, GH_HOST=host, code=3)
            self.assertEqual((result["error_code"], result["posted_url"], result["verified"]), ("invalid-receipt", None, False))
            self.assertNotIn("planted", self.log.read_text() + self.stderr + json.dumps(result))

    def test_dry_run_includes_check_and_participants_without_writes(self):
        result = self.invoke(*BODY, "--reply-to", "3000000000", "--dry-run", CASE="human")
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["comment_count"], 25)
        self.assertEqual(self.kinds, ["viewer", "check", "threads", "threads"])
        self.invoke(*THREAD, "--resolve-only", "--dry-run")
        self.assertEqual(self.kinds, ["read"])

    def test_help_writes_nothing(self):
        run = subprocess.run([SCRIPT, *BASE, "--help"], text=True, capture_output=True, env=self.env)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertFalse(self.log.exists())

    def test_failed_log_write_warns_without_changing_the_result(self):
        for flags, env, code in ((BODY, {}, 0), ([*BODY, *THREAD, "--resolve"], dict(CASE="human"), 1),
                                 (BODY, dict(CASE="no-url"), 3)):
            with self.subTest(code=code):
                logged = self.invoke(*flags, code=code, **env)
                stderr = self.stderr
                self.assertNotIn("action log", stderr)
                run = subprocess.run([SCRIPT, *BASE, *flags], input=TEXT, text=True, capture_output=True,
                                     env=dict(self.env, PR_THREAD_REPLY_LOG=str(self.root), **env))
                self.assertEqual(run.returncode, code, run.stderr)
                unlogged = json.loads(run.stdout)
                for summary in (logged, unlogged):
                    for key in ("action_id", "utc", "duration_ms"):
                        del summary[key]
                self.assertEqual(unlogged, logged)
                self.assertTrue(run.stderr.startswith(stderr), run.stderr)
                self.assertRegex(run.stderr[len(stderr):], r"\Apr-thread-reply: the action log was not written[^\n]*\n\Z")
                self.assertNotIn(TEXT, run.stderr)

    def test_log_survives_terminal(self):
        env = {k:v for k,v in self.env.items() if k not in ("PR_THREAD_REPLY_LOG", "PR_THREAD_REPLY_VIEWER_CACHE")}
        run = subprocess.run([sys.executable, PROBE, "--expect", '"outcome": *"resolved"', "--",
                              SCRIPT, *BASE, *THREAD, "--resolve-only"], env=env, capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("PASS", run.stdout)
        self.assertIn("pr-thread-reply/log.jsonl", run.stdout)


if __name__ == "__main__":
    unittest.main()
