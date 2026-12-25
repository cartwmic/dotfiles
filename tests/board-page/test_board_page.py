"""Tests for board-page: pure core unit tests + real-caller end-to-end journeys against local scripted HTTP backends."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[2]
BIN = ROOT / "dot_local/bin/executable_board-page"
MAIN_SKILL = ROOT / "dot_local/share/agent-harness/canonical/skills/main-inbox/SKILL.md"
PROFILE_PERSONAL = ROOT / "dot_local/share/agent-harness/canonical/instructions/profile-personal.md"
CHEZMOIIGNORE = ROOT / ".chezmoiignore"


def load_board_page():
    loader = importlib.machinery.SourceFileLoader("board_page_mod", str(BIN))
    spec = importlib.util.spec_from_loader("board_page_mod", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


BP = load_board_page()


class PureCoreTests(unittest.TestCase):
    def test_pure_summarize_extracts_finished_when_and_new_for_you(self):
        agent_item = {
            "tracker": "plane",
            "body": "Context paragraph.\n\nFinished when (widened): The owner has one fresh phone page across every tracker.\n",
        }
        self.assertEqual(
            BP.summarize_item(agent_item, private=False),
            "The owner has one fresh phone page across every tracker.",
        )
        pr_item = {
            "tracker": "github-pr",
            "is_pr": True,
            "repo": "owner/repo",
            "body": "Plane: AGENT-426\nNew for you: Asking Main to show the board returns a fresh phone page.\nBuilder: model",
        }
        self.assertEqual(
            BP.summarize_item(pr_item, private=False),
            "Asking Main to show the board returns a fresh phone page.",
        )
        # Private TickTick item shows only tracker metadata, never body prose.
        tt_item = {
            "tracker": "plane-tt",
            "project": "TT",
            "list": "Personal",
            "due": "2026-10-14T00:00:00Z",
            "repeat": True,
            "has_reminder": True,
            "filed": False,
            "body": "secret private notes that must not appear",
        }
        summary = BP.summarize_item(tt_item, private=True)
        self.assertEqual(summary, "TickTick \u00b7 Personal \u00b7 due 2026-10-14 \u00b7 repeats \u00b7 reminder")
        self.assertNotIn("secret private notes", summary)

    def test_pure_dedupe_merges_ticktick_and_github_and_keeps_unmirrored(self):
        plane = [
            {"project": "AGENT", "uuid": "u1", "sequence_id": 10, "title": "Fix backups", "body": "Finished when: Backups restore cleanly.", "state": "Backlog", "group": "backlog", "priority": "high", "updated": "2026-12-24T10:00Z", "external_source": "", "external_id": "", "labels": [], "url": "https://plane.example/u1"},
            {"project": "GH", "uuid": "u2", "sequence_id": 20, "title": "Old title", "body": "", "state": "Backlog", "group": "backlog", "priority": "none", "updated": "2026-12-24T09:00Z", "external_source": "github", "external_id": "owner/app#5", "labels": ["src:github"], "url": "https://plane.example/u2"},
            {"project": "TT", "uuid": "u3", "sequence_id": 3, "title": "Check air filter", "body": "private note", "state": "Backlog", "group": "backlog", "priority": "none", "updated": "2026-12-20T09:00Z", "external_source": "ticktick", "external_id": "tt-abc", "labels": ["src:ticktick", "list:Personal"], "url": "https://plane.example/u3"},
        ]
        ticktick = [
            {"id": "tt-abc", "title": "Check air filter", "list": "Personal", "due": "2026-09-05T00:00Z", "repeat": True, "has_reminder": False, "labels": [], "updated": "2026-12-20T09:00Z", "url": "https://ticktick.com/webapp/#p/p1/tasks/tt-abc"},
            {"id": "tt-new", "title": "Buy batteries", "list": "Inbox", "due": None, "repeat": False, "has_reminder": False, "labels": [], "updated": "2026-12-24T12:00Z", "url": "https://ticktick.com/webapp/#p/inbox/tasks/tt-new"},
        ]
        gh_issues = [
            {"external_id": "owner/app#5", "repo": "owner/app", "title": "Old title", "body": "Makes startup twice as fast.", "url": "https://github.com/owner/app/issues/5", "labels": [], "updated": "2026-12-24T11:00Z"},
            {"external_id": "owner/app#6", "repo": "owner/app", "title": "Fresh issue", "body": "Not yet mirrored into Plane.", "url": "https://github.com/owner/app/issues/6", "labels": [], "updated": "2026-12-24T12:00Z"},
        ]
        gh_prs = [
            {"external_id": "owner/app#7", "repo": "owner/app", "title": "Speed up tests", "body": "New for you: Test runs finish faster.", "url": "https://github.com/owner/app/pull/7", "draft": True, "updated": "2026-12-24T13:00Z"},
        ]
        gitea = [
            {"external_id": "owner/local-app#1", "repo": "owner/local-app", "title": "Bridge update", "body": "Adds mouse support.", "url": "https://gitea.example/owner/local-app/pulls/1", "is_pr": True, "draft": False, "updated": "2026-12-24T14:00Z"},
        ]
        merged = BP.dedupe_and_merge(plane, ticktick, gh_issues, gh_prs, gitea)
        by_id = {x["id"]: x for x in merged}
        self.assertEqual(set(by_id), {"AGENT-10", "GH-20", "TT-3", "tt:tt-new", "gh:owner/app#6", "gh-pr:owner/app#7", "gitea-pr:owner/local-app#1"})
        self.assertEqual(by_id["GH-20"]["why"], "Makes startup twice as fast.")
        self.assertEqual(by_id["GH-20"]["url"], "https://github.com/owner/app/issues/5")
        self.assertTrue(by_id["TT-3"]["private"])
        self.assertEqual(by_id["TT-3"]["body"], "")
        self.assertIn("due 2026-09-05", by_id["TT-3"]["why"])
        self.assertEqual(by_id["gh-pr:owner/app#7"]["why"], "Test runs finish faster.")
        self.assertTrue(by_id["gh-pr:owner/app#7"]["draft"])
        self.assertFalse(by_id["gitea-pr:owner/local-app#1"]["writable"])

    def test_pure_xss_and_unsafe_url_escaping(self):
        items = BP.dedupe_and_merge(
            [{"project": "AGENT", "uuid": "u1", "sequence_id": 1, "title": "</script><img src=x onerror=alert(1)>", "body": "<!-- comment --> hello world", "state": "Backlog", "group": "backlog", "priority": "none", "updated": "2026-12-24T00:00Z", "external_source": "", "external_id": "", "labels": [], "url": "javascript:alert(1)"}],
            [], [], [], [],
        )
        self.assertEqual(items[0]["url"], "")
        page = BP.render_html(items, BP.DEFAULT_CATS, [], "key-1", "25 December 2026")
        self.assertNotIn("</script><img", page)
        self.assertIn("<\\/script><img", page)
        self.assertNotIn("javascript:alert(1)", page)

    def test_html_renders_sortable_groups_and_persists_choices(self):
        items = BP.dedupe_and_merge(
            [
                {"project": "AGENT", "uuid": "u1", "sequence_id": 1, "title": "First item", "body": "Finished when: First works.", "state": "Backlog", "group": "backlog", "priority": "low", "updated": "2026-12-24T00:00Z", "external_source": "", "external_id": "", "labels": [], "url": "https://plane.example/1"},
                {"project": "TT", "uuid": "u2", "sequence_id": 2, "title": "Personal errand", "body": "private", "state": "Backlog", "group": "backlog", "priority": "none", "updated": "2026-12-24T01:00Z", "external_source": "ticktick", "external_id": "t2", "labels": ["list:Personal"], "url": ""},
            ],
            [], [], [], [],
        )
        notes = {
            "cats": {"home": "Home"},
            "items": {
                "AGENT-1": {"cat": "home", "title": "Better title", "why": "Plain benefit", "pick": "now", "size": "S"},
                "TT-2": {"cat": "home", "title": "Rewritten private", "why": "Rewritten why", "pick": "later"},
            },
        }
        overlaid, cats, has_picks = BP.apply_notes(items, notes)
        self.assertTrue(has_picks)
        by_id = {x["id"]: x for x in overlaid}
        self.assertEqual(by_id["AGENT-1"]["title"], "Better title")
        self.assertEqual(by_id["AGENT-1"]["why"], "Plain benefit")
        # Private item title and why are never rewritten by notes, even if pick/cat are set.
        self.assertEqual(by_id["TT-2"]["title"], "Personal errand")
        self.assertNotIn("Rewritten", by_id["TT-2"]["why"])
        self.assertEqual(by_id["TT-2"]["pick"], "later")

        page = BP.render_html(overlaid, cats, [], "board-key-test", "25 December 2026", has_picks)
        self.assertIn('id="groupBy"', page)
        self.assertIn('id="sortBy"', page)
        self.assertIn('id="send"', page)
        self.assertIn("window.storage.set(KEY", page)
        self.assertIn("window.storage.get(KEY", page)
        m = re.search(r'<script id="d" type="application/json">(.*?)</script>', page, re.S)
        self.assertIsNotNone(m)
        data = json.loads(m.group(1).replace("<\\/", "</"))
        self.assertEqual(data["key"], "board-key-test")
        self.assertEqual(len(data["rows"]), 2)

    def test_pure_plan_apply_idempotency_and_delta_resend(self):
        baseline = {
            "AGENT-1": {"tracker": "plane", "writable": True, "project": "AGENT", "uuid": "u1", "state": "Backlog", "group": "backlog", "priority": "low"},
            "AGENT-2": {"tracker": "plane", "writable": True, "project": "AGENT", "uuid": "u2", "state": "In Progress", "group": "started", "priority": "medium"},
            "gh-pr:o/r#1": {"tracker": "github-pr", "writable": False, "project": "", "uuid": "", "state": "Open PR", "group": "started", "priority": "none"},
        }
        with self.assertRaises(BP.NotSent):
            BP.plan_apply(baseline, {"picks": {"AGENT-1": "now"}, "sentAt": None}, [], "25 December 2026")
        plan1 = BP.plan_apply(
            baseline,
            {"picks": {"AGENT-1": "now", "AGENT-2": "now", "gh-pr:o/r#1": "drop"}, "sentAt": "2026-12-25T01:00:00Z"},
            [],
            "25 December 2026",
        )
        self.assertEqual([a["key"] for a in plan1["actions"]], ["AGENT-1"])
        self.assertEqual(plan1["actions"][0]["patch"], {"priority": "medium"})
        self.assertEqual(plan1["skipped"][0]["reason"], "already-started")
        self.assertEqual(plan1["readonly"][0]["key"], "gh-pr:o/r#1")

        # Re-running with same sentAt skips AGENT-1; re-sending with changed choice applies delta.
        applied = [{"key": "AGENT-1", "sent_at": "2026-12-25T01:00:00Z", "choice": "now", "new_state": "Backlog", "new_group": "backlog", "new_priority": "medium"}]
        plan2 = BP.plan_apply(baseline, {"picks": {"AGENT-1": "now"}, "sentAt": "2026-12-25T01:00:00Z"}, applied, "25 December 2026")
        self.assertEqual(plan2["actions"], [])
        self.assertEqual(plan2["skipped"][0]["reason"], "already-applied")

        plan3 = BP.plan_apply(baseline, {"picks": {"AGENT-1": "drop"}, "sentAt": "2026-12-25T02:00:00Z"}, applied, "25 December 2026")
        self.assertEqual(len(plan3["actions"]), 1)
        self.assertEqual(plan3["actions"][0]["expected_priority"], "medium")
        self.assertEqual(plan3["actions"][0]["patch"], {"state_group": "cancelled"})

    def test_pure_graphql_is_read_rejects_mutations(self):
        self.assertTrue(BP.graphql_is_read("query { viewer { login } }"))
        self.assertFalse(BP.graphql_is_read("mutation { closeIssue(input: {}) { clientMutationId } }"))
        self.assertFalse(BP.graphql_is_read("subscription { events { id } }"))

    def test_public_repo_hygiene_and_personal_only_chezmoiignore(self):
        src = BIN.read_text(encoding="utf-8")
        self.assertNotRegex(src, r"\.internal\.")
        self.assertNotIn("op://", src)
        self.assertIn(".local/bin/board-page", CHEZMOIIGNORE.read_text(encoding="utf-8"))
        self.assertIn("board-page", MAIN_SKILL.read_text(encoding="utf-8"))
        self.assertIn("show me the board", PROFILE_PERSONAL.read_text(encoding="utf-8"))


class ScriptedTrackers:
    """Real local HTTP server implementing Plane, TickTick, Gitea, and Shartifacts endpoints for journey tests."""

    def __init__(self):
        self.plane_issues = {
            "p-agent": [
                {"id": "uuid-a1", "sequence_id": 1, "name": "Build board page", "description_html": "<p>Finished when: One command builds the page.</p>", "state": "st-a-backlog", "priority": "low", "updated_at": "2026-12-24T10:00:00Z", "external_source": None, "external_id": None, "labels": []},
                {"id": "uuid-a2", "sequence_id": 2, "name": "Old cleanup", "description_html": "<p>Drop me.</p>", "state": "st-a-backlog", "priority": "none", "updated_at": "2026-12-23T10:00:00Z", "external_source": None, "external_id": None, "labels": []},
                {"id": "uuid-a3", "sequence_id": 3, "name": "Concurrent edit item", "description_html": "<p>Changed elsewhere.</p>", "state": "st-a-backlog", "priority": "low", "updated_at": "2026-12-24T09:00:00Z", "external_source": None, "external_id": None, "labels": []},
                {"id": "uuid-a4", "sequence_id": 4, "name": "Private family item SECRETTERM", "description_html": "<p>Sensitive details SECRETTERM</p>", "state": "st-a-backlog", "priority": "none", "updated_at": "2026-12-24T08:00:00Z", "external_source": None, "external_id": None, "labels": []},
            ],
            "p-gh": [
                {"id": "uuid-g1", "sequence_id": 10, "name": "Mirrored issue", "description_html": "<p>old</p>", "state": "st-g-backlog", "priority": "none", "updated_at": "2026-12-24T11:00:00Z", "external_source": "github", "external_id": "owner/repo#5", "labels": []},
            ],
            "p-tt": [
                {"id": "uuid-t1", "sequence_id": 4, "name": "Check smoke detectors", "description_html": "<p>private tt body</p>", "state": "st-t-backlog", "priority": "none", "updated_at": "2026-12-20T10:00:00Z", "external_source": "ticktick", "external_id": "tt-1", "labels": []},
            ],
        }
        self.plane_states = {
            "p-agent": [{"id": "st-a-backlog", "name": "Backlog", "group": "backlog"}, {"id": "st-a-prog", "name": "In Progress", "group": "started"}, {"id": "st-a-cancel", "name": "Cancelled", "group": "cancelled"}],
            "p-gh": [{"id": "st-g-backlog", "name": "Backlog", "group": "backlog"}, {"id": "st-g-cancel", "name": "Cancelled", "group": "cancelled"}],
            "p-tt": [{"id": "st-t-backlog", "name": "Backlog", "group": "backlog"}, {"id": "st-t-cancel", "name": "Cancelled", "group": "cancelled"}],
        }
        self.plane_comments = []
        self.plane_patches = []
        self.upstream_writes = []
        self.artifacts = {}
        self.storage = {}
        self.fail_ticktick = False
        self.gitea_issues_403 = False
        self.fail_all = False

    def start(self):
        state = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def send_json(self, code, obj):
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def read_json(self):
                n = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(n).decode("utf-8")) if n else {}

            def do_GET(self):
                if state.fail_all:
                    return self.send_json(503, {"error": "down"})
                path = self.path.split("?", 1)[0]
                if path == "/api/v1/workspaces/personal/projects/":
                    return self.send_json(200, {"results": [
                        {"id": "p-agent", "identifier": "AGENT"},
                        {"id": "p-gh", "identifier": "GH"},
                        {"id": "p-tt", "identifier": "TT"},
                    ]})
                m = re.fullmatch(r"/api/v1/workspaces/personal/projects/([^/]+)/(states|labels|issues)/", path)
                if m:
                    pid, kind = m.groups()
                    if kind == "states":
                        return self.send_json(200, {"results": state.plane_states[pid]})
                    if kind == "labels":
                        return self.send_json(200, {"results": []})
                    return self.send_json(200, {"results": state.plane_issues[pid], "next_page_results": False})
                m = re.fullmatch(r"/api/v1/workspaces/personal/projects/([^/]+)/issues/([^/]+)/", path)
                if m:
                    pid, uid = m.groups()
                    for it in state.plane_issues[pid]:
                        if it["id"] == uid:
                            return self.send_json(200, it)
                    return self.send_json(404, {"error": "not found"})
                # TickTick
                if path == "/open/v1/project":
                    if state.fail_ticktick:
                        return self.send_json(500, {"error": "boom"})
                    return self.send_json(200, [{"id": "tt-p1", "name": "Personal", "closed": False}])
                if path == "/open/v1/project/tt-p1/data":
                    return self.send_json(200, {"tasks": [{"id": "tt-1", "projectId": "tt-p1", "title": "Check smoke detectors", "status": 0, "dueDate": "2026-10-14T00:00Z", "repeatFlag": "RRULE:FREQ=MONTHLY"}]})
                if path == "/open/v1/project/inbox/data":
                    return self.send_json(200, {"tasks": [{"id": "tt-2", "projectId": "inbox", "title": "Unsynced private errand", "status": 0}]})
                # Gitea
                if path == "/api/v1/repos/search":
                    return self.send_json(200, {"data": [
                        {"full_name": "owner/mirror-repo", "mirror": True, "archived": False, "open_pr_counter": 5, "open_issues_count": 5},
                        {"full_name": "owner/local-app", "mirror": False, "archived": False, "open_pr_counter": 1, "open_issues_count": 1},
                    ]})
                if path == "/api/v1/repos/owner/local-app/pulls":
                    return self.send_json(200, [{"number": 14, "title": "Gitea PR title", "body": "Improves budget sync.", "html_url": "https://gitea.example/owner/local-app/pulls/14", "draft": False, "updated_at": "2026-12-24T12:00:00Z"}])
                if path == "/api/v1/repos/owner/local-app/issues":
                    if state.gitea_issues_403:
                        return self.send_json(403, {"message": "token lacks read:issue"})
                    return self.send_json(200, [{"number": 2, "title": "Gitea issue", "body": "Fix local config.", "html_url": "https://gitea.example/owner/local-app/issues/2", "updated_at": "2026-12-24T11:00:00Z"}])
                return self.send_json(404, {"path": path})

            def do_PATCH(self):
                path = self.path.split("?", 1)[0]
                m = re.fullmatch(r"/api/v1/workspaces/personal/projects/([^/]+)/issues/([^/]+)/", path)
                if m:
                    pid, uid = m.groups()
                    body = self.read_json()
                    state.plane_patches.append((pid, uid, body))
                    for it in state.plane_issues[pid]:
                        if it["id"] == uid:
                            it.update(body)
                            return self.send_json(200, it)
                state.upstream_writes.append(("PATCH", path))
                return self.send_json(404, {})

            def do_POST(self):
                path = self.path.split("?", 1)[0]
                body = self.read_json()
                m = re.fullmatch(r"/api/v1/workspaces/personal/projects/([^/]+)/issues/([^/]+)/comments/", path)
                if m:
                    pid, uid = m.groups()
                    state.plane_comments.append((pid, uid, body.get("comment_html", "")))
                    return self.send_json(201, {"id": "c-1"})
                if path == "/api/artifacts":
                    aid = "art%04d" % (len(state.artifacts) + 1)
                    state.artifacts[aid] = body
                    return self.send_json(201, {"id": aid})
                m = re.fullmatch(r"/api/artifacts/([^/]+)/storage", path)
                if m:
                    aid = m.group(1)
                    op = body.get("op")
                    key = body.get("key")
                    if op == "set":
                        state.storage[(aid, key)] = body.get("value")
                        return self.send_json(200, {"ok": True})
                    if op == "get":
                        return self.send_json(200, {"key": key, "value": state.storage.get((aid, key))})
                state.upstream_writes.append(("POST", path))
                return self.send_json(404, {})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    @property
    def url(self):
        return "http://127.0.0.1:%d" % self.port

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class JourneyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="board-page-test-"))
        self.srv = ScriptedTrackers().start()
        self.gh_log = self.tmp / "gh-calls.log"
        self.gh_bin = self.tmp / "fake-gh"
        gh_repos_payload = {
            "data": {
                "viewer": {
                    "repositories": {
                        "pageInfo": {"hasNextPage": False},
                        "nodes": [{
                            "nameWithOwner": "owner/repo",
                            "isPrivate": False,
                            "issues": {
                                "pageInfo": {"hasNextPage": False},
                                "nodes": [
                                    {"number": 5, "title": "Mirrored issue", "body": "Speeds up deploy.", "url": "https://github.com/owner/repo/issues/5", "createdAt": "2026-12-24T00:00Z", "updatedAt": "2026-12-24T11:00Z", "labels": {"nodes": []}},
                                    {"number": 9, "title": "Unmirrored GH issue", "body": "Fresh GitHub issue.", "url": "https://github.com/owner/repo/issues/9", "createdAt": "2026-12-24T00:00Z", "updatedAt": "2026-12-24T12:00Z", "labels": {"nodes": []}},
                                ],
                            },
                            "pullRequests": {
                                "pageInfo": {"hasNextPage": False},
                                "nodes": [
                                    {"number": 42, "title": "Add board page", "body": "New for you: Phone board page across every tracker.", "url": "https://github.com/owner/repo/pull/42", "isDraft": False, "createdAt": "2026-12-24T00:00Z", "updatedAt": "2026-12-24T13:00Z"},
                                ],
                            },
                        }],
                    }
                }
            }
        }
        gh_projects_payload = {"data": {"viewer": {"projectsV2": {"pageInfo": {"hasNextPage": False}, "nodes": []}}}}
        self.gh_bin.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "with open(%r, 'a') as f: f.write(' '.join(sys.argv[1:]) + '\\n')\n"
            "if os.environ.get('FAKE_GH_FAIL') == '1': sys.exit(1)\n"
            "q = sys.argv[-1]\n"
            "print(%r if 'projectsV2' in q else %r)\n"
            % (str(self.gh_log), json.dumps(gh_projects_payload), json.dumps(gh_repos_payload)),
            encoding="utf-8",
        )
        self.gh_bin.chmod(stat.S_IRWXU)

        self.pub_bin = self.tmp / "fake-publish"
        self.pub_bin.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys, urllib.request\n"
            "args = sys.argv[1:]\n"
            "title = args[args.index('--title') + 1]\n"
            "html = open(args[-1], encoding='utf-8').read()\n"
            "req = urllib.request.Request(%r + '/api/artifacts', data=json.dumps({'title': '[UNVOUCHED] ' + title, 'kind': 'html', 'content': html}).encode(), headers={'Content-Type': 'application/json'}, method='POST')\n"
            "aid = json.loads(urllib.request.urlopen(req).read())['id']\n"
            "print(aid)\n"
            "print(%r + '/view/' + aid)\n" % (self.srv.url, self.srv.url),
            encoding="utf-8",
        )
        self.pub_bin.chmod(stat.S_IRWXU)

        self.terms_file = self.tmp / "terms"
        self.terms_file.write_text("# local private terms\nSECRETTERM\n", encoding="utf-8")
        self.state_dir = self.tmp / "state"
        self.log_file = self.tmp / "board-page.jsonl"

    def tearDown(self):
        self.srv.stop()

    def env(self, **extra):
        out = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(self.tmp),
            "PLANE_BASE_URL": self.srv.url,
            "PLANE_WORKSPACE_SLUG": "personal",
            "PLANE_API_KEY": "test-plane-secret-token",
            "PLANE_SYNC_TICKTICK_BASE": self.srv.url,
            "PLANE_SYNC_TICKTICK_TOKEN": "test-ticktick-secret-token",
            "BOARD_PAGE_GH_BIN": str(self.gh_bin),
            "BOARD_PAGE_GITEA_URL": self.srv.url,
            "BOARD_PAGE_GITEA_TOKEN": "test-gitea-secret-token",
            "SHARTIFACT_API_URL": self.srv.url + "/api/artifacts",
            "SHARTIFACT_PUBLISH_BIN": str(self.pub_bin),
            "PUBLIC_TEXT_TERMS_FILE": str(self.terms_file),
            "BOARD_PAGE_STATE_DIR": str(self.state_dir),
            "BOARD_PAGE_LOG": str(self.log_file),
            "BOARD_PAGE_NOW": "2026-12-25T04:00:00Z",
        }
        out.update(extra)
        return out

    def run_cmd(self, *args, **extra_env):
        return subprocess.run([sys.executable, str(BIN), *args], env=self.env(**extra_env), capture_output=True, text=True, timeout=30)

    def test_publish_all_trackers_deduped_and_main_hook(self):
        res = self.run_cmd()
        self.assertEqual(res.returncode, 0, res.stderr)
        aid, view_url, storage_key = res.stdout.strip().splitlines()
        self.assertTrue(view_url.endswith("/view/" + aid))
        self.assertIn(aid, self.srv.artifacts)

        html_doc = self.srv.artifacts[aid]["content"]
        m = re.search(r'<script id="d" type="application/json">(.*?)</script>', html_doc, re.S)
        data = json.loads(m.group(1).replace("<\\/", "</"))
        ids = {r["id"] for r in data["rows"]}
        # Plane AGENT (4) + mirrored GH-10 (deduped with owner/repo#5) + unmirrored GH #9 + GH PR #42
        # + mirrored TT-4 (deduped with tt-1) + unmirrored tt-2 + Gitea PR #14 + Gitea issue #2 (mirror repo skipped).
        self.assertEqual(
            ids,
            {"AGENT-1", "AGENT-2", "AGENT-3", "AGENT-4", "GH-10", "gh:owner/repo#9", "gh-pr:owner/repo#42", "TT-4", "tt:tt-2", "gitea-pr:owner/local-app#14", "gitea:owner/local-app#2"},
        )
        by_id = {r["id"]: r for r in data["rows"]}
        self.assertEqual(by_id["GH-10"]["w"], "Speeds up deploy.")
        self.assertEqual(by_id["gh-pr:owner/repo#42"]["w"], "Phone board page across every tracker.")
        self.assertIn("due 2026-10-14", by_id["TT-4"]["w"])
        self.assertIn("repeats", by_id["TT-4"]["w"])
        self.assertEqual(storage_key, data["key"])
        # Main instructions and skill route "show me the board" to board-page.
        self.assertIn("show me the board", PROFILE_PERSONAL.read_text(encoding="utf-8"))
        self.assertIn("board-page apply", MAIN_SKILL.read_text(encoding="utf-8"))

    def test_apply_writes_plane_skips_changed_and_preserves_upstream(self):
        pub = self.run_cmd("publish")
        self.assertEqual(pub.returncode, 0, pub.stderr)
        aid, _, storage_key = pub.stdout.strip().splitlines()

        # Before Send (no sentAt): exits 3, writes nothing.
        self.srv.storage[(aid, storage_key)] = json.dumps({"picks": {"AGENT-1": "now"}, "sentAt": None})
        not_sent = self.run_cmd("apply", aid, "--go")
        self.assertEqual(not_sent.returncode, 3, not_sent.stderr)
        self.assertEqual(self.srv.plane_patches, [])

        # Simulate concurrent edit on AGENT-3 before apply.
        self.srv.plane_issues["p-agent"][2]["priority"] = "high"

        # Save real choices with sentAt across Plane, mirrored TT, GitHub PR, Gitea PR, unsynced TickTick.
        self.srv.storage[(aid, storage_key)] = json.dumps({
            "picks": {
                "AGENT-1": "now",
                "AGENT-2": "drop",
                "AGENT-3": "later",
                "TT-4": "drop",
                "gh-pr:owner/repo#42": "now",
                "gitea-pr:owner/local-app#14": "drop",
                "tt:tt-2": "later",
            },
            "sentAt": "2026-12-25T04:05:00Z",
        })

        # Dry run writes nothing.
        dry = self.run_cmd("apply", aid)
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("DRY AGENT-1 now", dry.stdout)
        self.assertIn("SKIP AGENT-3 (later): changed meanwhile", dry.stdout)
        self.assertEqual(self.srv.plane_patches, [])

        # Live apply writes only Plane items that did not change meanwhile.
        go = self.run_cmd("apply", aid, "--go")
        self.assertEqual(go.returncode, 0, go.stderr)
        self.assertIn("APPLY AGENT-1 now", go.stdout)
        self.assertIn("APPLY AGENT-2 drop {'state': 'Cancelled'}", go.stdout)
        self.assertIn("APPLY TT-4 drop {'state': 'Cancelled'}", go.stdout)
        self.assertIn("SKIP AGENT-3 (later): changed meanwhile", go.stdout)
        self.assertIn("Outside Plane (not changed upstream):", go.stdout)
        self.assertIn("gh-pr:owner/repo#42 now", go.stdout)
        self.assertIn("gitea-pr:owner/local-app#14 drop", go.stdout)
        self.assertIn("Plane mirrors cancelled (upstream GitHub/TickTick untouched): TT-4", go.stdout)

        patched_uids = {uid: body for _, uid, body in self.srv.plane_patches}
        self.assertEqual(patched_uids["uuid-a1"], {"priority": "medium"})
        self.assertEqual(patched_uids["uuid-a2"], {"state": "st-a-cancel"})
        self.assertEqual(patched_uids["uuid-t1"], {"state": "st-t-cancel"})
        self.assertNotIn("uuid-a3", patched_uids)
        self.assertEqual(len(self.srv.plane_comments), 3)
        self.assertEqual(self.srv.upstream_writes, [])

        # Re-running apply --go with same sentAt is a clean idempotent no-op.
        again = self.run_cmd("apply", aid, "--go")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(len(self.srv.plane_comments), 3)

    def test_private_tasks_keep_verbatim_title_and_logs_stay_clean(self):
        snap = self.run_cmd("collect")
        self.assertEqual(snap.returncode, 0, snap.stderr)
        collected = json.loads(snap.stdout)
        by_id = {x["id"]: x for x in collected["items"]}
        self.assertTrue(by_id["TT-4"]["private"])
        self.assertEqual(by_id["TT-4"]["body"], "")
        self.assertTrue(by_id["AGENT-4"]["private"])
        self.assertEqual(by_id["AGENT-4"]["body"], "")
        self.assertEqual(by_id["AGENT-4"]["why"], "")

        pub = self.run_cmd("publish")
        self.assertEqual(pub.returncode, 0, pub.stderr)
        aid = pub.stdout.strip().splitlines()[0]

        # Inspect log and baseline: zero titles, descriptions, private terms, or tokens.
        log_text = self.log_file.read_text(encoding="utf-8")
        baseline_text = (self.state_dir / ("%s.json" % aid)).read_text(encoding="utf-8")
        for blob in (log_text, baseline_text):
            for forbidden in ("SECRETTERM", "Check smoke detectors", "Unsynced private errand", "test-plane-secret-token", "test-ticktick-secret-token", "test-gitea-secret-token", "Build board page"):
                self.assertNotIn(forbidden, blob)

        # §14 log replay & usage counts: two valid JSON lines with ts, run_id, duration_ms, outcome.
        rows = [json.loads(line) for line in log_text.splitlines() if line.strip()]
        self.assertEqual(len(rows), 2)
        self.assertEqual([r["command"] for r in rows], ["collect", "publish"])
        self.assertTrue(all(r["outcome"] == "ok" and isinstance(r["duration_ms"], int) for r in rows))

    def test_partial_tracker_failure_publishes_with_top_banner(self):
        self.srv.fail_ticktick = True
        self.srv.gitea_issues_403 = True
        res = self.run_cmd("publish")
        self.assertEqual(res.returncode, 0, res.stderr)
        aid = res.stdout.strip().splitlines()[0]
        html_doc = self.srv.artifacts[aid]["content"]
        m = re.search(r'<script id="d" type="application/json">(.*?)</script>', html_doc, re.S)
        data = json.loads(m.group(1).replace("<\\/", "</"))
        self.assertTrue(any("TickTick" in w for w in data["warnings"]))
        self.assertTrue(any("Gitea issues in owner/local-app" in w for w in data["warnings"]))
        rows = [json.loads(line) for line in self.log_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(rows[-1]["outcome"], "partial")
        self.assertGreaterEqual(rows[-1]["warnings"], 2)

        # When every tracker fails, command exits 1 and logs outcome=failed.
        self.srv.fail_all = True
        fail = self.run_cmd("publish", FAKE_GH_FAIL="1")
        self.assertEqual(fail.returncode, 1)
        rows = [json.loads(line) for line in self.log_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(rows[-1]["outcome"], "failed")


if __name__ == "__main__":
    unittest.main()
