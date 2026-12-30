"""Unit and end-to-end scripted-server tests for Gitea-only repo support across the wrapped PR, issue, check, review, and land path."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "dot_local/share/agent-harness/workflow_clients"))
sys.path.insert(0, str(ROOT / "tests/support"))
import bin_render  # noqa: E402
import gitea_forge  # noqa: E402
import public_text_table  # noqa: E402

PR_OPEN = bin_render.script("pr-open", bin_render.PERSONAL)
ISSUE_OPEN = bin_render.script("issue-open", bin_render.PERSONAL)
PR_BODY_CHECK = bin_render.script("pr-body-check", bin_render.PERSONAL)
PR_RECORD = ROOT / "dot_local/bin/executable_pr-record"
PUBLIC_TEXT_CHECK = ROOT / "dot_local/bin/executable_public-text-check"
COMMENT_SYNC = ROOT / "dot_local/bin/executable_comment-sync"
CI_MAIN_STATUS = ROOT / "dot_local/bin/executable_ci-main-status"
GITEA_HELPER = ROOT / "dot_local/share/agent-harness/workflow_clients/gitea_forge.py"
PR_PLANE_KEY = ROOT / "dot_local/share/agent-harness/hooks/pr_plane_key.py"
AGENT_REFUSE = ROOT / "dot_local/bin/executable_agent-refuse"


class PureUnitTests(unittest.TestCase):
    def test_parse_remote_url_variants(self):
        self.assertEqual(
            gitea_forge.parse_remote_url("https://gitea.internal.cartwmic.com/cartwmic/budget-steward.git"),
            ("gitea.internal.cartwmic.com", "cartwmic/budget-steward"),
        )
        self.assertEqual(
            gitea_forge.parse_remote_url("git@gitea.internal.cartwmic.com:cartwmic/budget-steward.git"),
            ("gitea.internal.cartwmic.com", "cartwmic/budget-steward"),
        )
        self.assertEqual(
            gitea_forge.parse_remote_url("gitea.internal.cartwmic.com/cartwmic/budget-steward"),
            ("gitea.internal.cartwmic.com", "cartwmic/budget-steward"),
        )
        self.assertEqual(
            gitea_forge.parse_remote_url("127.0.0.1:9999/cartwmic/demo"),
            ("127.0.0.1:9999", "cartwmic/demo"),
        )
        self.assertIsNone(gitea_forge.parse_remote_url("cartwmic/dotfiles"))

    def test_resolve_repo_preserves_github_ssh_aliases(self):
        old_host = os.environ.pop("GITEA_HOST", None)
        old_api = os.environ.pop("GITEA_API_URL", None)
        try:
            self.assertEqual(
                gitea_forge.resolve_repo("gitea.internal.cartwmic.com/cartwmic/demo"),
                {
                    "forge": "gitea",
                    "host": "gitea.internal.cartwmic.com",
                    "slug": "cartwmic/demo",
                    "repo_arg": "gitea.internal.cartwmic.com/cartwmic/demo",
                },
            )
            self.assertEqual(
                gitea_forge.resolve_repo("cartwmic/budget-steward", cwd="/tmp")["forge"],
                "gitea",
            )
            self.assertEqual(
                gitea_forge.resolve_repo("cartwmic/dotfiles", cwd="/tmp")["forge"],
                "github",
            )
            self.assertEqual(
                gitea_forge.resolve_repo("git@github-personal:cartwmic/dotfiles.git"),
                {"forge": "github", "host": "github.com", "slug": "cartwmic/dotfiles", "repo_arg": "cartwmic/dotfiles"},
            )
            ssh_gitea = gitea_forge.resolve_repo("ssh://git@gitea.internal.cartwmic.com:2222/cartwmic/dotfiles.git")
            self.assertEqual(ssh_gitea["forge"], "gitea")
            self.assertEqual(ssh_gitea["host"], "gitea.internal.cartwmic.com")
            self.assertEqual(gitea_forge.gitea_api(ssh_gitea["host"]), "https://gitea.internal.cartwmic.com/api/v1")
            with self.assertRaises(ValueError):
                gitea_forge.resolve_repo("git.example.org/cartwmic/dotfiles")
            with self.assertRaises(ValueError):
                gitea_forge.resolve_repo("ssh://git@git.example.org/cartwmic/dotfiles.git")
            with self.assertRaises(ValueError):
                gitea_forge.resolve_repo("git@git.example.org:cartwmic/dotfiles.git")
            with self.assertRaises(ValueError):
                gitea_forge.resolve_repo("git.example.org:cartwmic/dotfiles.git")
        finally:
            if old_host is not None:
                os.environ["GITEA_HOST"] = old_host
            if old_api is not None:
                os.environ["GITEA_API_URL"] = old_api

    def test_normalize_ts(self):
        self.assertEqual(gitea_forge.normalize_ts("2026-12-08T11:14:36.123456+00:00"), "2026-12-08T11:14:36Z")
        self.assertEqual(gitea_forge.normalize_ts("2026-12-08T03:14:36-08:00"), "2026-12-08T11:14:36Z")
        self.assertEqual(gitea_forge.normalize_ts("0001-01-01T00:00:00Z"), "")


class FakeGiteaState:
    def __init__(self, host, slug, origin_git, token="test-secret-token", private=True):
        self.host = host
        self.slug = slug
        self.origin_git = Path(origin_git)
        self.token = token
        self.private = private
        self.pulls = {}
        self.issues = {}
        self.issue_comments = {}
        self.reviews = {}
        self.review_comments = {}
        self.statuses = {}
        self.commits = {}
        self.labels = [{"id": 10, "name": "bug"}, {"id": 11, "name": "docs"}]
        self.milestones = [{"id": 5, "title": "v1"}]
        self.merges = []
        self.posted_statuses = []
        self.fail_patch_prs = set()
        self.next_pr = 47
        self.next_issue = 1

    def git(self, *args):
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e"}
        return subprocess.run(["git", "--git-dir", str(self.origin_git), *args], env=env, check=True, capture_output=True, text=True).stdout.strip()

    def main_sha(self):
        return self.git("rev-parse", "refs/heads/main")


def start_fake_gitea(state):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _auth_ok(self):
            return self.headers.get("Authorization") == f"token {state.token}"

        def _send(self, code, payload=None):
            self.send_response(code)
            if payload is not None:
                data = json.dumps(payload).encode("utf-8")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_header("Content-Length", "0")
                self.end_headers()

        def _read_json(self):
            length = int(self.headers.get("Content-Length") or "0")
            return json.loads(self.rfile.read(length).decode("utf-8")) if length else {}

        def do_GET(self):
            if not self._auth_ok():
                return self._send(401, {"message": "missing or wrong token"})
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            base = f"/api/v1/repos/{state.slug}"
            if path == base:
                return self._send(200, {"full_name": state.slug, "private": state.private, "default_branch": "main"})
            if path == f"{base}/branches/main":
                return self._send(200, {"name": "main", "commit": {"id": state.main_sha()}})
            if path == f"{base}/branch_protections/main":
                return self._send(404, {"message": "not found"})
            if path == f"{base}/labels":
                return self._send(200, state.labels if qs.get("page", ["1"])[0] == "1" else [])
            if path == f"{base}/milestones":
                return self._send(200, state.milestones if qs.get("page", ["1"])[0] == "1" else [])
            if path == f"{base}/pulls":
                want = (qs.get("state") or ["open"])[0]
                items = [p for p in state.pulls.values() if p["state"] == want]
                return self._send(200, items if qs.get("page", ["1"])[0] == "1" else [])
            if path.startswith(f"{base}/pulls/"):
                rest = path[len(f"{base}/pulls/"):].split("/")
                num = int(rest[0])
                pull = state.pulls.get(num)
                if not pull:
                    return self._send(404, {"message": "no such pull"})
                if len(rest) == 1:
                    return self._send(200, pull)
                if rest[1] == "commits":
                    return self._send(200, state.commits.get(num, []) if qs.get("page", ["1"])[0] == "1" else [])
                if rest[1] == "reviews" and len(rest) == 2:
                    return self._send(200, state.reviews.get(num, []) if qs.get("page", ["1"])[0] == "1" else [])
                if rest[1] == "reviews" and len(rest) == 4 and rest[3] == "comments":
                    rid = int(rest[2])
                    return self._send(200, state.review_comments.get((num, rid), []))
            if path.startswith(f"{base}/issues/") and path.endswith("/comments"):
                num = int(path[len(f"{base}/issues/"):].split("/")[0])
                return self._send(200, state.issue_comments.get(num, []) if qs.get("page", ["1"])[0] == "1" else [])
            if path.startswith(f"{base}/commits/") and path.endswith("/status"):
                sha = path[len(f"{base}/commits/"):].split("/")[0]
                items = state.statuses.get(sha, [])
                combined = items[0]["status"] if items else ""
                return self._send(200, {"state": combined, "total_count": len(items), "statuses": items})
            if path.startswith(f"{base}/commits/") and path.endswith("/statuses"):
                sha = path[len(f"{base}/commits/"):].split("/")[0]
                return self._send(200, state.statuses.get(sha, []) if qs.get("page", ["1"])[0] == "1" else [])
            return self._send(404, {"message": f"unhandled GET {path}"})

        def do_POST(self):
            if not self._auth_ok():
                return self._send(401, {"message": "missing or wrong token"})
            path = urlparse(self.path).path
            base = f"/api/v1/repos/{state.slug}"
            body = self._read_json()
            if path == f"{base}/pulls":
                while state.next_pr in state.pulls:
                    state.next_pr += 1
                num = state.next_pr
                state.next_pr += 1
                head_sha = state.git("rev-parse", f"refs/heads/{body['head']}")
                state.git("update-ref", f"refs/pull/{num}/head", head_sha)
                pull = {
                    "number": num,
                    "state": "open",
                    "merged": False,
                    "draft": body["title"].startswith("WIP:"),
                    "title": body["title"],
                    "body": body["body"],
                    "html_url": f"http://{state.host}/{state.slug}/pulls/{num}",
                    "head": {"ref": body["head"], "sha": head_sha, "repo": {"full_name": state.slug}},
                    "base": {"ref": body["base"], "sha": state.main_sha()},
                    "merge_commit_sha": None,
                }
                state.pulls[num] = pull
                return self._send(201, pull)
            if path.startswith(f"{base}/pulls/") and path.endswith("/merge"):
                num = int(path[len(f"{base}/pulls/"):].split("/")[0])
                pull = state.pulls[num]
                if body.get("head_commit_id") != pull["head"]["sha"]:
                    return self._send(409, {"message": "head_commit_id mismatch"})
                tree = state.git("rev-parse", f"{pull['head']['sha']}^{{tree}}")
                base_sha = state.main_sha()
                merge_sha = state.git("commit-tree", tree, "-p", base_sha, "-m", f"Merge #{num}")
                state.git("update-ref", "refs/heads/main", merge_sha)
                state.merges.append((num, body, merge_sha))
                pull["state"] = "closed"
                pull["merged"] = True
                pull["merge_commit_sha"] = merge_sha
                return self._send(200, None)
            if path.startswith(f"{base}/statuses/"):
                sha = path[len(f"{base}/statuses/"):]
                rec = {"context": body.get("context"), "status": body.get("state")}
                state.posted_statuses.append((sha, body))
                state.statuses.setdefault(sha, []).insert(0, rec)
                return self._send(201, rec)
            if path == f"{base}/issues":
                num = state.next_issue
                state.next_issue += 1
                issue = {
                    "number": num,
                    "title": body["title"],
                    "body": body["body"],
                    "labels": body.get("labels", []),
                    "assignees": body.get("assignees", []),
                    "milestone": body.get("milestone"),
                    "html_url": f"http://{state.host}/{state.slug}/issues/{num}",
                }
                state.issues[num] = issue
                return self._send(201, issue)
            return self._send(404, {"message": f"unhandled POST {path}"})

        def do_PATCH(self):
            if not self._auth_ok():
                return self._send(401, {"message": "missing or wrong token"})
            path = urlparse(self.path).path
            base = f"/api/v1/repos/{state.slug}"
            body = self._read_json()
            if path.startswith(f"{base}/pulls/"):
                num = int(path[len(f"{base}/pulls/"):].split("/")[0])
                if num in state.fail_patch_prs:
                    return self._send(500, {"message": "injected patch failure"})
                pull = state.pulls[num]
                if "body" in body:
                    pull["body"] = body["body"]
                if "title" in body:
                    pull["title"] = body["title"]
                if "state" in body:
                    pull["state"] = body["state"]
                return self._send(200, pull)
            return self._send(404, {"message": f"unhandled PATCH {path}"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


class ScriptedGiteaJourneyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gitea-journey-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.bin = self.tmp / "bin"
        self.state_dir = self.tmp / "state"
        self.bin.mkdir()
        (self.home / ".local/share/agent-harness/hooks").mkdir(parents=True)
        (self.home / ".local/share/agent-harness/workflow_clients").mkdir(parents=True)
        (self.home / ".local/share/agent-harness/hooks/profile").write_text("personal\n")
        shutil.copy2(PR_PLANE_KEY, self.home / ".local/share/agent-harness/hooks/pr_plane_key.py")
        parity_table = ROOT / "dot_local/share/agent-harness/hooks/parity_table.py"
        if parity_table.is_file():
            shutil.copy2(parity_table, self.home / ".local/share/agent-harness/hooks/parity_table.py")
        shutil.copy2(GITEA_HELPER, self.home / ".local/share/agent-harness/workflow_clients/gitea_forge.py")
        (self.home / ".local/share/agent-harness/public-text-classes.json").write_text(public_text_table.render("personal"))

        for name, src in (
            ("pr-open", PR_OPEN),
            ("issue-open", ISSUE_OPEN),
            ("pr-body-check", PR_BODY_CHECK),
            ("pr-record", PR_RECORD),
            ("public-text-check", PUBLIC_TEXT_CHECK),
            ("comment-sync", COMMENT_SYNC),
            ("ci-main-status", CI_MAIN_STATUS),
            ("agent-refuse", AGENT_REFUSE),
        ):
            dest = self.bin / name
            shutil.copy2(src, dest)
            dest.chmod(0o755)
        (self.bin / "plane-item").write_text(
            "#!/bin/sh\n"
            "if [ \"$1\" = exists ] && [ \"$2\" = AGENT-139 ]; then exit 0; fi\n"
            "if [ \"$1\" = show ] && [ \"$2\" = AGENT-139 ]; then echo '{\"group\":\"started\"}'; exit 0; fi\n"
            "exit 3\n"
        )
        (self.bin / "plane-item").chmod(0o755)

        self.origin = self.tmp / "origin.git"
        self.work = self.tmp / "work"
        git_env = {**os.environ, "HOME": str(self.home), "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e"}

        def g(cwd, *args):
            return subprocess.run(["git", *args], cwd=cwd, env=git_env, check=True, capture_output=True, text=True).stdout.strip()

        g(self.tmp, "init", "-q", "--bare", "-b", "main", str(self.origin))
        g(self.tmp, "clone", "-q", str(self.origin), str(self.work))
        (self.work / "README.md").write_text("budget steward\n")
        g(self.work, "add", "README.md")
        g(self.work, "commit", "-q", "-m", "initial")
        g(self.work, "push", "-q", "origin", "main")
        self.main_sha = g(self.work, "rev-parse", "HEAD")

        g(self.work, "checkout", "-q", "-b", "docs/coordinator-relay-route")
        (self.work / "STATE.md").write_text("relay\n")
        g(self.work, "add", "STATE.md")
        g(self.work, "commit", "-q", "-m", "docs: route steward escalations")
        self.head_sha = g(self.work, "rev-parse", "HEAD")
        self.head_tree = g(self.work, "rev-parse", "HEAD^{tree}")

        self.gitea_state = FakeGiteaState("127.0.0.1:0", "cartwmic/budget-steward", self.origin, private=True)
        self.server = start_fake_gitea(self.gitea_state)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.host = f"127.0.0.1:{self.server.server_port}"
        self.gitea_state.host = self.host

        g(self.work, "remote", "set-url", "origin", f"http://{self.host}/cartwmic/budget-steward.git")
        g(self.work, "config", "remote.origin.pushurl", str(self.origin))

        node_bin = shutil.which("node")
        extra_path = f":{os.path.dirname(node_bin)}" if node_bin else ""
        self.env = {
            **os.environ,
            "HOME": str(self.home),
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@e",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@e",
            "XDG_STATE_HOME": str(self.state_dir),
            "PATH": f"{self.bin}{extra_path}:/usr/bin:/bin",
            "GITEA_HOST": self.host,
            "GITEA_API_URL": f"http://{self.host}/api/v1",
            "CI_MAIN_STATUS_GITEA_API": f"http://{self.host}/api/v1",
            "CI_MAIN_STATUS_GITEA_GIT": str(self.origin),
            "GITEA_TOKEN": "test-secret-token",
            "CI_MAIN_STATUS_GITEA_TOKEN": "test-secret-token",
            "GITEA_FORGE_HELPER": str(self.home / ".local/share/agent-harness/workflow_clients/gitea_forge.py"),
        }

    def run_cmd(self, argv, cwd=None, extra_env=None):
        env = {**self.env, **(extra_env or {})}
        return subprocess.run(argv, cwd=cwd or self.work, env=env, capture_output=True, text=True, timeout=60)

    def test_pr_open_create_edit_body_check_kgate_precedence_and_pr_record(self):
        body = self.tmp / "body.md"
        body.write_text("Plane: AGENT-139\n\nRoute budget steward escalations.\n")

        res = self.run_cmd(["pr-open", "--title", "docs: coordinator relay", "--body-file", str(body), "--draft"])
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn(f"http://{self.host}/cartwmic/budget-steward/pulls/47", res.stdout)
        self.assertIn("/emitted/review/budget-steward#47/pr-record.md", res.stdout)
        self.assertEqual(self.gitea_state.git("rev-parse", "refs/heads/docs/coordinator-relay-route"), self.head_sha)
        self.assertEqual(self.gitea_state.pulls[47]["title"], "WIP: docs: coordinator relay")
        self.assertTrue((self.home / ".local/share/agent-traces/emitted/review/budget-steward#47/body.src.md").is_file())

        bad_body = self.tmp / "bad.md"
        bad_body.write_text("No plane line here.\n")
        res_bad = self.run_cmd(["pr-open", "--edit", "47", "--body-file", str(bad_body)])
        self.assertEqual(res_bad.returncode, 1)

        intents_dir = self.state_dir / "coordinator/intents"
        intents_dir.mkdir(parents=True, exist_ok=True)
        intent_sha = "a" * 64
        (intents_dir / f"{intent_sha}.json").write_text(json.dumps({"repo": "cartwmic/budget-steward", "plane": "Plane: AGENT-139"}))
        edited = self.tmp / "edited.md"
        edited.write_text(f"Intent: {intent_sha}\n\nDEFER (AGENT-139): follow-up item\n")
        res_edit = self.run_cmd(["pr-open", "--edit", "47", "--repo", f"{self.host}/cartwmic/budget-steward", "--title", "docs: coordinator relay", "--body-file", str(edited)])
        self.assertEqual(res_edit.returncode, 0, res_edit.stdout + res.stderr)
        self.assertEqual(self.gitea_state.pulls[47]["title"], "docs: coordinator relay")
        self.assertEqual(self.gitea_state.pulls[47]["body"], f"Plane: AGENT-139\nIntent: {intent_sha}\n\nDEFER (AGENT-139): follow-up item\n")

        bad_defer = self.tmp / "bad-defer.md"
        bad_defer.write_text("Plane: AGENT-139\n\nDEFER (NOPE-999): missing item\n")
        self.assertEqual(self.run_cmd(["pr-open", "--edit", "47", "--body-file", str(bad_defer)]).returncode, 1)

        kgate_log = self.tmp / "kgate.jsonl"
        kgate_log.write_text(json.dumps({"repo": "budget-steward", "tree": self.head_tree, "ran": True, "cmd": "npm run typecheck && npm test", "exit": 1, "id": "job-fail"}) + "\n")
        self.gitea_state.statuses[self.head_sha] = [{"context": "unit", "status": "success"}]
        res_fail = self.run_cmd(["pr-body-check", f"{self.host}/cartwmic/budget-steward", "47"], extra_env={"CI_MAIN_STATUS_KGATE_LOG": str(kgate_log)})
        self.assertEqual(res_fail.returncode, 1, "failing kgate run must beat green Gitea status")

        kgate_log.write_text(json.dumps({"repo": "budget-steward", "tree": self.head_tree, "ran": True, "cmd": "npm run typecheck && npm test", "exit": 0, "id": "job-ok"}) + "\n")
        self.gitea_state.reviews[47] = [{"id": 91, "state": "COMMENTED", "user": {"login": "reviewer"}, "body": "", "submitted_at": "2026-12-08T11:01:00+00:00"}]
        self.gitea_state.review_comments[(47, 91)] = [{"id": 92, "user": {"login": "reviewer"}, "body": "Unresolved", "path": "STATE.md", "original_position": 1, "resolver": None, "created_at": "2026-12-08T11:01:00+00:00"}]
        res_thread = self.run_cmd(["pr-body-check", f"{self.host}/cartwmic/budget-steward", "47"], extra_env={"CI_MAIN_STATUS_KGATE_LOG": str(kgate_log)})
        self.assertEqual(res_thread.returncode, 1, "unresolved Gitea thread must fail pr-body-check")
        self.gitea_state.review_comments[(47, 91)][0]["resolver"] = {"login": "reviewer"}

        res_check = self.run_cmd(["pr-body-check", f"{self.host}/cartwmic/budget-steward", "47"], extra_env={"CI_MAIN_STATUS_KGATE_LOG": str(kgate_log)})
        self.assertEqual(res_check.returncode, 0, res_check.stdout + res_check.stderr)

        orig_body = self.gitea_state.pulls[47]["body"]
        self.gitea_state.pulls[47]["body"] = "Plane: AGENT-139\n\nDEFER (NOPE-999): missing item\n"
        self.assertEqual(self.run_cmd(["pr-body-check", f"{self.host}/cartwmic/budget-steward", "47"], extra_env={"CI_MAIN_STATUS_KGATE_LOG": str(kgate_log)}).returncode, 1)
        self.gitea_state.pulls[47]["body"] = orig_body

        self.gitea_state.pulls[47]["state"] = "closed"
        self.gitea_state.pulls[47]["merged"] = False
        res_closed = self.run_cmd(["pr-open", "--edit", "47", "--body-file", str(edited)])
        self.assertEqual(res_closed.returncode, 2)
        self.assertIn("is closed", res_closed.stderr)

        self.gitea_state.pulls[47]["merged"] = True
        res_merged = self.run_cmd(["pr-open", "--edit", "47", "--body-file", str(edited)])
        self.assertEqual(res_merged.returncode, 2)
        self.assertIn("is merged", res_merged.stderr)

        rec = self.run_cmd(["pr-record", "path", "https://gitea.internal.cartwmic.com/cartwmic/budget-steward/pulls/47"])
        self.assertEqual(rec.returncode, 0, rec.stderr)
        self.assertTrue(rec.stdout.strip().endswith("/emitted/review/budget-steward#47/pr-record.md"))

    def test_issue_open_dry_run_comma_labels_and_refusals(self):
        body = self.tmp / "issue.md"
        body.write_text("Track Gitea support.\n")

        dry = self.run_cmd(["issue-open", "--title", "Gitea issue", "--body-file", str(body), "--label", "bug,docs", "--dry-run"])
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        self.assertIn("issue-create", dry.stdout)
        self.assertEqual(self.gitea_state.issues, {})

        created = self.run_cmd(["issue-open", "--title", "Gitea issue", "--body-file", str(body), "--label", "bug,docs", "--milestone", "v1", "--assignee", "cartwmic"])
        self.assertEqual(created.returncode, 0, created.stdout + created.stderr)
        self.assertIn(f"http://{self.host}/cartwmic/budget-steward/issues/1", created.stdout)
        self.assertEqual(self.gitea_state.issues[1]["title"], "Gitea issue")
        self.assertEqual(self.gitea_state.issues[1]["body"], "Track Gitea support.\n")
        self.assertEqual(self.gitea_state.issues[1]["labels"], [10, 11])
        self.assertEqual(self.gitea_state.issues[1]["assignees"], ["cartwmic"])
        self.assertEqual(self.gitea_state.issues[1]["milestone"], 5)

        claim_body = self.tmp / "claim.md"
        claim_body.write_text("Contains {{claim:abc123}}.\n")
        self.assertEqual(self.run_cmd(["issue-open", "--title", "Bad claim", "--body-file", str(claim_body)]).returncode, 1)

        bad_proj = self.run_cmd(["issue-open", "--title", "Bad", "--body-file", str(body), "--project", "board"])
        self.assertEqual(bad_proj.returncode, 2)

        self.gitea_state.private = False
        priv_body = self.tmp / "priv.md"
        priv_body.write_text("Plane: AGENT-139\n\nPath /Users/someone/secret.txt\n")
        self.assertEqual(self.run_cmd(["issue-open", "--title", "Public issue", "--body-file", str(priv_body)]).returncode, 1)
        self.assertEqual(self.run_cmd(["pr-open", "--title", "Public PR", "--body-file", str(priv_body)]).returncode, 1)
        self.gitea_state.private = True

    def test_public_text_check_and_comment_sync_key_normalization(self):
        vis = self.run_cmd(["public-text-check", "--repo", f"{self.host}/cartwmic/budget-steward", "--visibility"])
        self.assertEqual((vis.returncode, vis.stdout.strip()), (0, "private"))

        self.gitea_state.private = False
        vis_pub = self.run_cmd(["public-text-check", "--repo", f"{self.host}/cartwmic/budget-steward", "--visibility"])
        self.assertEqual((vis_pub.returncode, vis_pub.stdout.strip()), (0, "public"))

        self.gitea_state.pulls[47] = {
            "number": 47,
            "state": "open",
            "merged": False,
            "draft": False,
            "title": "Plain title",
            "body": "Plane: AGENT-139\n\nClean body.",
            "html_url": f"http://{self.host}/cartwmic/budget-steward/pulls/47",
            "head": {"ref": "docs/coordinator-relay-route", "sha": self.head_sha, "repo": {"full_name": "cartwmic/budget-steward"}},
            "base": {"ref": "main", "sha": self.main_sha},
        }
        self.gitea_state.commits[47] = [{"sha": self.head_sha, "commit": {"message": "docs: clean commit"}}]
        ptc = self.run_cmd(["public-text-check", "--repo", f"{self.host}/cartwmic/budget-steward", "--pr", "47"])
        self.assertEqual(ptc.returncode, 0, ptc.stdout + ptc.stderr)

        self.gitea_state.pulls[47]["body"] = "Plane: AGENT-139\n\nPath /Users/someone/secret.txt"
        kgate_ok = self.tmp / "kgate-pub.jsonl"
        kgate_ok.write_text(json.dumps({"repo": "budget-steward", "tree": self.head_tree, "ran": True, "cmd": "npm run typecheck && npm test", "exit": 0, "id": "job-pub"}) + "\n")
        ptc_refuse = self.run_cmd(["public-text-check", "--repo", f"{self.host}/cartwmic/budget-steward", "--pr", "47"])
        self.assertEqual(ptc_refuse.returncode, 1, "public Gitea PR with home path must be refused")
        pbc_pub_refuse = self.run_cmd(["pr-body-check", f"{self.host}/cartwmic/budget-steward", "47"], extra_env={"CI_MAIN_STATUS_KGATE_LOG": str(kgate_ok)})
        self.assertEqual(pbc_pub_refuse.returncode, 1, "pr-body-check must refuse private details on public Gitea PR even with green kgate")
        self.gitea_state.pulls[47]["body"] = "Plane: AGENT-139\n\nClean body."

        self.gitea_state.issue_comments[47] = [
            {"id": 101, "user": {"login": "cartwmic"}, "body": "Please double check this.", "created_at": "2026-12-08T11:00:00.500+00:00", "updated_at": "2026-12-08T11:00:00.500+00:00"}
        ]
        self.gitea_state.reviews[47] = [
            {"id": 201, "state": "COMMENTED", "user": {"login": "cartwmic"}, "body": "", "submitted_at": "2026-12-08T11:01:00+00:00"}
        ]
        self.gitea_state.review_comments[(47, 201)] = [
            {"id": 301, "user": {"login": "cartwmic"}, "body": "Fix line 1", "path": "STATE.md", "original_position": 1, "resolver": None, "created_at": "2026-12-08T11:01:00+00:00"}
        ]
        cs = self.run_cmd(["comment-sync", "check", "--pr", "cartwmic/budget-steward#47", "--from", "cartwmic"])
        self.assertEqual(cs.returncode, 1, cs.stdout + cs.stderr)
        self.assertIn("issue:101  cartwmic  2026-12-08T11:00:00Z", cs.stdout)
        self.assertIn("review:301  cartwmic  2026-12-08T11:01:00Z", cs.stdout)
        self.assertIn("resolve them on Gitea:", cs.stdout)

        ack = self.run_cmd(["comment-sync", "ack", "--pr", "cartwmic/budget-steward#47"])
        self.assertEqual(ack.returncode, 0, ack.stdout + ack.stderr)

        still_open = self.run_cmd(["comment-sync", "check", "--pr", f"{self.host}/cartwmic/budget-steward#47", "--from", "cartwmic"])
        self.assertEqual(still_open.returncode, 1, "acknowledged unresolved thread must still block")
        self.assertNotIn("issue:101", still_open.stdout, "bare and host-qualified ack keys must match")

        self.gitea_state.review_comments[(47, 201)][0]["resolver"] = {"login": "cartwmic"}
        cs2 = self.run_cmd(["comment-sync", "check", "--pr", f"{self.host}/cartwmic/budget-steward#47", "--from", "cartwmic"])
        self.assertEqual(cs2.returncode, 0, cs2.stdout + cs2.stderr)

        bad_host = self.run_cmd(["comment-sync", "check", "--pr", "git.example.org/cartwmic/dotfiles#47", "--from", "cartwmic"])
        self.assertEqual(bad_host.returncode, 2, "comment-sync must refuse unsupported explicit host")

    def test_land_io_status_post_merge_pin_and_github_wip_preservation(self):
        self.assertEqual(self.run_cmd(["git", "push", "-q", "origin", "HEAD:refs/heads/docs/coordinator-relay-route"]).returncode, 0)
        self.assertEqual(self.run_cmd(["git", "config", f"url.{self.origin}.insteadOf", f"http://{self.host}/cartwmic/budget-steward.git"]).returncode, 0)
        self.gitea_state.git("update-ref", "refs/pull/47/head", self.head_sha)
        self.gitea_state.pulls[47] = {
            "number": 47,
            "state": "open",
            "merged": False,
            "draft": False,
            "title": "docs: coordinator relay",
            "body": "Plane: AGENT-139\n",
            "html_url": f"http://{self.host}/cartwmic/budget-steward/pulls/47",
            "head": {"ref": "docs/coordinator-relay-route", "sha": self.head_sha, "repo": {"full_name": "cartwmic/budget-steward"}},
            "base": {"ref": "main", "sha": self.main_sha},
        }
        self.gitea_state.statuses[self.head_sha] = [{"context": "land/reviewed", "status": "success"}]
        empty_kgate = self.tmp / "empty-kgate.jsonl"
        empty_kgate.write_text("")
        res_reviewed_only = self.run_cmd(
            ["ci-main-status", "--merge-gate", f"{self.host}/cartwmic/budget-steward", "--pr", "47"],
            extra_env={"CI_MAIN_STATUS_KGATE_LOG": str(empty_kgate)},
        )
        self.assertEqual(res_reviewed_only.returncode, 1, "land/reviewed status alone must not pass Gitea merge gate")
        self.gitea_state.statuses.pop(self.head_sha, None)

        kgate_log = self.tmp / "kgate.jsonl"
        kgate_log.write_text(json.dumps({"repo": "budget-steward", "tree": self.head_tree, "ran": True, "cmd": "npm run typecheck && npm test", "exit": 0, "id": "job-land"}) + "\n")
        self.gitea_state.reviews[47] = [{"id": 501, "state": "COMMENTED", "user": {"login": "other"}, "body": "", "submitted_at": "2026-12-08T11:01:00+00:00"}]
        self.gitea_state.review_comments[(47, 501)] = [{"id": 502, "user": {"login": "other"}, "body": "Open thread", "path": "STATE.md", "original_position": 1, "resolver": None, "created_at": "2026-12-08T11:01:00+00:00"}]
        (self.home / ".local/bin").mkdir(parents=True, exist_ok=True)
        for name, src in (("ci-main-status", CI_MAIN_STATUS), ("comment-sync", COMMENT_SYNC), ("public-text-check", PUBLIC_TEXT_CHECK)):
            shutil.copy2(src, self.home / ".local/bin" / name)
            (self.home / ".local/bin" / name).chmod(0o755)
        for wf_helper in ("land-evidence.py", "land-flag.py", "notice_delivery.py"):
            shutil.copy2(ROOT / "dot_local/share/agent-harness/workflow_clients" / wf_helper,
                         self.home / ".local/share/agent-harness/workflow_clients" / wf_helper)
        wf_root = self.tmp / "wfroot"
        (wf_root / ".t3/workflows").mkdir(parents=True)
        (wf_root / ".local/share").mkdir(parents=True)
        shutil.copy2(ROOT / "dot_t3/workflows/land.ts", wf_root / ".t3/workflows/land.ts")
        (wf_root / ".local/share/agent-harness").symlink_to(ROOT / "dot_local/share/agent-harness")
        node_script = (
            "globalThis.T3 = { workflow() {}, step() {} };\n"
            "globalThis.Effect = { fn: f => f, gen: f => f, promise: f => f() };\n"
            "globalThis.Schema = { Struct: x => x, Array: x => x, String: 's', Number: 'n', Boolean: 'b', optionalKey: x => x };\n"
            "const { clients } = await import(" + json.dumps(str(wf_root / ".t3/workflows/land.ts")) + ");\n"
            "const io = clients({ repo: 'cartwmic/budget-steward', project: 'p', projectPath: process.cwd(), prs: [47], heads: [], override: '', change_id: 'cid' });\n"
            "const f = await io.forge();\n"
            "const cur = await io.current();\n"
            "const pin = await io.pin(47);\n"
            "const base = await io.fetchAll([pin]);\n"
            "const prot = await io.protection(true);\n"
            "let premergeThreadRefused = false;\n"
            "try { await io.premerge(pin, { base, head: pin.head, tree: '' }, [pin], null, true, prot); } catch (e) { premergeThreadRefused = /Unresolved review threads/i.test(String(e?.message || e)); }\n"
            "console.log(JSON.stringify({ premergeThreadRefused }));\n"
        )
        res_pre = self.run_cmd(
            ["node", "--experimental-strip-types", "--input-type=module", "-e", node_script],
            extra_env={"CI_MAIN_STATUS_KGATE_LOG": str(kgate_log)},
        )
        self.assertEqual(res_pre.returncode, 0, res_pre.stdout + res_pre.stderr)
        self.assertTrue(json.loads(res_pre.stdout)["premergeThreadRefused"], "land.ts premerge must refuse unresolved Gitea thread")
        self.gitea_state.review_comments[(47, 501)][0]["resolver"] = {"login": "other"}

        node_script = (
            "globalThis.T3 = { workflow() {}, step() {} };\n"
            "globalThis.Effect = { fn: f => f, gen: f => f, promise: f => f() };\n"
            "globalThis.Schema = { Struct: x => x, Array: x => x, String: 's', Number: 'n', Boolean: 'b', optionalKey: x => x };\n"
            "const { clients } = await import(" + json.dumps(str(wf_root / ".t3/workflows/land.ts")) + ");\n"
            "const io = clients({ repo: 'cartwmic/budget-steward', project: 'p', projectPath: process.cwd(), prs: [47], heads: [], override: '', change_id: 'cid' });\n"
            "const f = await io.forge();\n"
            "const cur = await io.current();\n"
            "const pin = await io.pin(47);\n"
            "const base = await io.fetchAll([pin]);\n"
            "const prot = await io.protection(true);\n"
            "await io.ci(pin, prot, [pin], 0);\n"
            "const combined = await io.compose([pin], prot);\n"
            "const synthHead = (await io.git('commit-tree', combined.tree, '-p', base, '-m', 'Integrate')).trim();\n"
            "const intPin = await io.integrate({ base, head: synthHead, tree: combined.tree }, [pin], 'run-int');\n"
            "await io.cleanup('run-int', synthHead);\n"
            "await io.api('statuses/' + pin.head, '-f', 'context=land/reviewed', '-f', 'state=success');\n"
            "const ghPin = io.toPin({ number: 1, draft: false, state: 'open', title: 'WIP: ready on github', body: '', base: { ref: 'main' }, head: { ref: 'b', sha: pin.head, repo: { full_name: 'cartwmic/budget-steward' } } }, false);\n"
            "let giteaDraftRejected = false, giteaWipRejected = false;\n"
            "try { io.toPin({ number: 2, draft: true, state: 'open', title: 'Ready', body: '', base: { ref: 'main' }, head: { ref: 'b', sha: pin.head, repo: { full_name: 'cartwmic/budget-steward' } } }, true); } catch { giteaDraftRejected = true; }\n"
            "try { io.toPin({ number: 3, draft: false, state: 'open', title: 'WIP: draft', body: '', base: { ref: 'main' }, head: { ref: 'b', sha: pin.head, repo: { full_name: 'cartwmic/budget-steward' } } }, true); } catch { giteaWipRejected = true; }\n"
            "const mergeSha = await io.merge(pin, combined, [pin], null, true, async () => {});\n"
            "console.log(JSON.stringify({ forge: f.forge, cur, base, combinedTree: combined.tree, pinHead: pin.head, ghTitle: ghPin.title, giteaDraftRejected, giteaWipRejected, mergeSha }));\n"
        )
        res = self.run_cmd(
            ["node", "--experimental-strip-types", "--input-type=module", "-e", node_script],
            extra_env={"CI_MAIN_STATUS_KGATE_LOG": str(kgate_log)},
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(data["forge"], "gitea")
        self.assertEqual(data["cur"], self.main_sha)
        self.assertEqual(data["base"], self.main_sha)
        self.assertEqual(data["combinedTree"], self.head_tree)
        self.assertEqual(data["pinHead"], self.head_sha)
        self.assertEqual(data["ghTitle"], "WIP: ready on github")
        self.assertTrue(data["giteaDraftRejected"])
        self.assertTrue(data["giteaWipRejected"])
        self.assertEqual(len(self.gitea_state.posted_statuses), 1)
        self.assertEqual(self.gitea_state.posted_statuses[0][1], {"context": "land/reviewed", "state": "success"})
        self.assertEqual(len(self.gitea_state.merges), 1)
        self.assertTrue(self.gitea_state.pulls[47]["merged"])
        merge_sha = data["mergeSha"]
        self.assertEqual(self.gitea_state.git("rev-parse", f"{merge_sha}^1"), self.main_sha)
        self.assertEqual(self.gitea_state.git("rev-parse", f"{merge_sha}^{{tree}}"), self.head_tree)

    def test_change_land_look_runs_on_gitea_without_gh(self):
        self.assertEqual(self.run_cmd(["git", "push", "-q", "origin", "HEAD:refs/heads/docs/coordinator-relay-route"]).returncode, 0)
        self.assertEqual(self.run_cmd(["git", "config", f"url.{self.origin}.insteadOf", f"http://{self.host}/cartwmic/budget-steward.git"]).returncode, 0)
        self.gitea_state.git("update-ref", "refs/pull/47/head", self.head_sha)
        self.gitea_state.pulls[47] = {
            "number": 47,
            "state": "open",
            "merged": False,
            "draft": False,
            "title": "docs: coordinator relay",
            "body": "Plane: AGENT-139\n",
            "html_url": f"http://{self.host}/cartwmic/budget-steward/pulls/47",
            "head": {"ref": "docs/coordinator-relay-route", "sha": self.head_sha, "repo": {"full_name": "cartwmic/budget-steward"}},
            "base": {"ref": "main", "sha": self.main_sha},
        }
        self.gitea_state.pulls[48] = {
            "number": 48,
            "state": "open",
            "merged": False,
            "draft": False,
            "title": "WIP: gitea draft PR",
            "body": "Plane: AGENT-139\n",
            "html_url": f"http://{self.host}/cartwmic/budget-steward/pulls/48",
            "head": {"ref": "docs/coordinator-relay-route", "sha": self.head_sha, "repo": {"full_name": "cartwmic/budget-steward"}},
            "base": {"ref": "main", "sha": self.main_sha},
        }
        change_bin = ROOT / "dot_local/bin/executable_change"
        res = self.run_cmd(["node", str(change_bin), "land", "--look"])
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("Left out: #47:", res.stdout)
        self.assertIn("Left out: #48: It is a draft.", res.stdout)
        self.assertIn("Nothing is ready to merge.", res.stdout)

        (self.bin / "t3").write_text(
            "#!/bin/sh\n"
            "if [ \"$1\" = workflow ] && [ \"$2\" = show ]; then echo '{\"run\":{\"status\":\"completed\",\"endedAt\":\"2026-12-29T00:00:00Z\",\"retired\":false}}'; exit 0; fi\n"
            "if [ \"$1\" = workflow ] && [ \"$2\" = start ]; then echo '{\"runId\":\"run-gitea-1\"}'; exit 0; fi\n"
            "exit 0\n"
        )
        (self.bin / "t3").chmod(0o755)
        (self.home / ".config/agent-harness").mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / "dot_local/share/agent-harness/design-principles.md",
                     self.home / ".local/share/agent-harness/design-principles.md")
        seats_dest = self.home / ".local/share/agent-harness/seats"
        if not seats_dest.exists():
            seats_dest.symlink_to(ROOT / "dot_local/share/agent-harness/seats")
        mod = subprocess.run(
            ["chezmoi", "execute-template", "--source", str(ROOT), "--override-data", '{"profile":"personal"}'],
            input=(ROOT / "dot_config/private_agent-harness/modify_seat-models.json.tmpl").read_text(),
            capture_output=True, text=True, check=True,
        ).stdout
        seed = subprocess.run(["sh", "-c", mod], input="", capture_output=True, text=True, check=True).stdout
        seed = subprocess.run(["sh", "-c", mod], input=seed, capture_output=True, text=True, check=True).stdout
        (self.home / ".config/agent-harness/seat-models.json").write_text(seed)

        (self.home / ".local/bin").mkdir(parents=True, exist_ok=True)
        local_change = self.home / ".local/bin/change"
        shutil.copy2(change_bin, local_change)
        local_change.chmod(0o755)
        for sub in ("change", "agent_check"):
            dest = self.home / ".local/share/agent-harness" / sub
            if not dest.exists():
                dest.symlink_to(ROOT / "dot_local/share/agent-harness" / sub)
        for wf_file in ("land-io.ts", "land-ready.ts"):
            dest = self.home / ".local/share/agent-harness/workflow_clients" / wf_file
            if not dest.exists():
                dest.symlink_to(ROOT / "dot_local/share/agent-harness/workflow_clients" / wf_file)
        (self.home / ".local/share/agent-harness/workflow_clients/land-evidence.py").write_text(
            "import json, sys\n"
            "kind = sys.argv[1]\n"
            "if kind == 'project': print(json.dumps('proj-gitea-1'))\n"
            "elif kind == 'history': print(json.dumps({'answer': None, 'pending': False, 'withdrawn': {}, 'unopened': []}))\n"
            "else: print(json.dumps(None))\n"
        )

        rev_dir = self.state_dir / "coordinator/reviews/cartwmic-budget-steward-47"
        rev_dir.mkdir(parents=True, exist_ok=True)
        (rev_dir / "1.json").write_text(json.dumps({
            "type": "round", "head": self.head_sha, "fork": self.main_sha, "intent": "a" * 64, "run": "r1",
        }))
        (rev_dir / "2.json").write_text(json.dumps({
            "type": "answer", "round": 1,
            "reviewer": {"name": "neon", "model": "m", "executedModel": "m", "kind": "full", "covered": [], "skipped": [], "fits": True, "fitsReason": ""},
            "findings": [{"key": "line-4", "where": "a:1", "breaks": "bug", "happens": "when", "serious": True, "already": False}],
        }))
        res_settle = self.run_cmd(["node", str(local_change), "settle", "47", "1-neon-1", "fixed", "repaired and verified"])
        self.assertEqual(res_settle.returncode, 0, res_settle.stdout + res_settle.stderr)
        self.assertTrue((rev_dir / "3.json").is_file(), "change settle must write mark entry on Gitea without gh")

        res_rev = self.run_cmd(["node", str(local_change), "review", "47"])
        self.assertEqual(res_rev.returncode, 0, res_rev.stdout + res_rev.stderr)
        self.assertIn("Started. Read t3 workflow show run-gitea-1", res_rev.stdout)

    def test_ad_hoc_non_npm_gitea_kgate_and_integration_fast_fail(self):
        self.assertEqual(self.run_cmd(["git", "push", "-q", "origin", "HEAD:refs/heads/docs/coordinator-relay-route"]).returncode, 0)
        self.assertEqual(self.run_cmd(["git", "config", f"url.{self.origin}.insteadOf", f"http://{self.host}/cartwmic/budget-steward.git"]).returncode, 0)
        self.gitea_state.git("update-ref", "refs/pull/47/head", self.head_sha)
        self.gitea_state.slug = "cartwmic/py-tool"
        self.gitea_state.pulls[47] = {
            "number": 47,
            "state": "open",
            "merged": False,
            "draft": False,
            "title": "feat: python tool",
            "body": "Plane: AGENT-139\n",
            "html_url": f"http://{self.host}/cartwmic/py-tool/pulls/47",
            "head": {"ref": "docs/coordinator-relay-route", "sha": self.head_sha, "repo": {"full_name": "cartwmic/py-tool"}},
            "base": {"ref": "main", "sha": self.main_sha},
        }
        py_kgate = self.tmp / "py-kgate.jsonl"
        # A failed full suite followed by a different passing command on the same tree must stay RED.
        py_kgate.write_text(
            json.dumps({"repo": "py-tool", "tree": self.head_tree, "ran": True, "cmd": "pytest -q", "exit": 1, "id": "job-py-fail"}) + "\n"
            + json.dumps({"repo": "py-tool", "tree": self.head_tree, "ran": True, "cmd": "ruff check", "exit": 0, "id": "job-py-lint"}) + "\n"
        )
        res_gate_red = self.run_cmd(
            ["ci-main-status", "--merge-gate", f"{self.host}/cartwmic/py-tool", "--pr", "47"],
            extra_env={"CI_MAIN_STATUS_KGATE_LOG": str(py_kgate)},
        )
        self.assertEqual(res_gate_red.returncode, 1, "passing lint must not hide an earlier failed suite on the same tree")
        self.assertIn("RED", res_gate_red.stdout)
        # Re-running the failed suite and passing clears it.
        with py_kgate.open("a") as fh:
            fh.write(json.dumps({"repo": "py-tool", "tree": self.head_tree, "ran": True, "cmd": "pytest -q", "exit": 0, "id": "job-py-pass"}) + "\n")
        res_gate = self.run_cmd(
            ["ci-main-status", "--merge-gate", f"{self.host}/cartwmic/py-tool", "--pr", "47"],
            extra_env={"CI_MAIN_STATUS_KGATE_LOG": str(py_kgate)},
        )
        self.assertEqual(res_gate.returncode, 0, res_gate.stdout + res_gate.stderr)
        self.assertIn("GREEN", res_gate.stdout)

        # Combined Gitea integration commit with no kgate receipt fails fast instead of waiting 30 minutes.
        self.gitea_state.slug = "cartwmic/budget-steward"
        self.gitea_state.pulls[47]["html_url"] = f"http://{self.host}/cartwmic/budget-steward/pulls/47"
        self.gitea_state.pulls[47]["head"]["repo"]["full_name"] = "cartwmic/budget-steward"
        empty_kgate = self.tmp / "empty-int.jsonl"
        empty_kgate.write_text("")
        (self.home / ".local/bin").mkdir(parents=True, exist_ok=True)
        shutil.copy2(CI_MAIN_STATUS, self.home / ".local/bin/ci-main-status")
        (self.home / ".local/bin/ci-main-status").chmod(0o755)
        wf_root = self.tmp / "wfroot-int"
        (wf_root / ".t3/workflows").mkdir(parents=True)
        (wf_root / ".local/share").mkdir(parents=True)
        shutil.copy2(ROOT / "dot_t3/workflows/land.ts", wf_root / ".t3/workflows/land.ts")
        (wf_root / ".local/share/agent-harness").symlink_to(ROOT / "dot_local/share/agent-harness")
        node_script = (
            "globalThis.T3 = { workflow() {}, step() {} };\n"
            "globalThis.Effect = { fn: f => f, gen: f => f, promise: f => f() };\n"
            "globalThis.Schema = { Struct: x => x, Array: x => x, String: 's', Number: 'n', Boolean: 'b', optionalKey: x => x };\n"
            "const { clients } = await import(" + json.dumps(str(wf_root / ".t3/workflows/land.ts")) + ");\n"
            "const io = clients({ repo: 'cartwmic/budget-steward', project: 'p', projectPath: process.cwd(), prs: [47], heads: [], override: '', change_id: 'cid' });\n"
            "const pin = await io.pin(47);\n"
            "const base = await io.fetchAll([pin]);\n"
            "const prot = await io.protection(true);\n"
            "const synthHead = (await io.git('commit-tree', " + json.dumps(self.head_tree) + ", '-p', base, '-m', 'Integrate')).trim();\n"
            "const intPin = await io.integrate({ base, head: synthHead, tree: " + json.dumps(self.head_tree) + " }, [pin], 'run-ff');\n"
            "let err = '';\n"
            "try { await io.ci(intPin, prot, [pin], 60_000); } catch (e) { err = String(e?.message || e); }\n"
            "await io.cleanup('run-ff', synthHead);\n"
            "console.log(JSON.stringify({ err }));\n"
        )
        res_ff = self.run_cmd(
            ["node", "--experimental-strip-types", "--input-type=module", "-e", node_script],
            extra_env={"CI_MAIN_STATUS_KGATE_LOG": str(empty_kgate), "MERGE_GATE_GITEA_INTEGRATION_WAIT_MS": "1", "MERGE_GATE_POLL_MS": "1"},
        )
        self.assertEqual(res_ff.returncode, 0, res_ff.stdout + res_ff.stderr)
        self.assertIn("rebase onto main and run kgate", json.loads(res_ff.stdout)["err"])

    def test_full_land_and_review_workflows_on_gitea_without_gh(self):
        self.assertEqual(self.run_cmd(["git", "push", "-q", "origin", "HEAD:refs/heads/docs/coordinator-relay-route"]).returncode, 0)
        self.assertEqual(self.run_cmd(["git", "remote", "set-url", "origin", "https://gitea.internal.cartwmic.com/cartwmic/budget-steward.git"]).returncode, 0)
        self.assertEqual(self.run_cmd(["git", "config", f"url.{self.origin}.insteadOf", "https://gitea.internal.cartwmic.com/cartwmic/budget-steward.git"]).returncode, 0)
        self.gitea_state.git("update-ref", "refs/pull/47/head", self.head_sha)
        intent_obj = {
            "repo": "cartwmic/budget-steward",
            "source": "AGENT-139",
            "lines": ["1. Update steward state."],
            "exclusions": [],
            "plane": "Plane: AGENT-139",
            "design": "design: skipped one small reversible edit.",
            "exceptions": [],
            "examples": ["Update state cleanly."],
            "recommendation": "Approve.",
        }
        intent_sha = subprocess.run(
            ["node", "--experimental-strip-types", "--input-type=module", "-e",
             f"import {{ hashIntent }} from {json.dumps(str(ROOT / 'dot_local/share/agent-harness/change/intent.ts'))}; console.log(hashIntent({json.dumps(intent_obj)}));"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        intent_obj["sha256"] = intent_sha
        intent_dir = self.state_dir / "coordinator/intents"
        intent_dir.mkdir(parents=True, exist_ok=True)
        (intent_dir / f"{intent_sha}.json").write_text(json.dumps(intent_obj))

        self.gitea_state.pulls[47] = {
            "number": 47,
            "state": "open",
            "merged": False,
            "draft": False,
            "title": "docs: coordinator relay",
            "body": f"Plane: AGENT-139\nIntent: {intent_sha}\nBuilder: gemini-4-neon\n",
            "html_url": f"http://{self.host}/cartwmic/budget-steward/pulls/47",
            "head": {"ref": "docs/coordinator-relay-route", "sha": self.head_sha, "repo": {"full_name": "cartwmic/budget-steward"}},
            "base": {"ref": "main", "sha": self.main_sha},
        }
        kgate_log = self.tmp / "kgate-wf.jsonl"
        kgate_log.write_text(json.dumps({"repo": "budget-steward", "tree": self.head_tree, "ran": True, "cmd": "npm run typecheck && npm test", "exit": 0, "id": "job-wf"}) + "\n")
        (self.home / ".local/bin").mkdir(parents=True, exist_ok=True)
        for name, src in (("ci-main-status", CI_MAIN_STATUS), ("comment-sync", COMMENT_SYNC), ("public-text-check", PUBLIC_TEXT_CHECK)):
            shutil.copy2(src, self.home / ".local/bin" / name)
            (self.home / ".local/bin" / name).chmod(0o755)
        for wf_helper in ("land-evidence.py", "land-flag.py", "notice_delivery.py"):
            shutil.copy2(ROOT / "dot_local/share/agent-harness/workflow_clients" / wf_helper,
                         self.home / ".local/share/agent-harness/workflow_clients" / wf_helper)
        (self.home / ".config/agent-harness").mkdir(parents=True, exist_ok=True)
        mod = subprocess.run(
            ["chezmoi", "execute-template", "--source", str(ROOT), "--override-data", '{"profile":"personal"}'],
            input=(ROOT / "dot_config/private_agent-harness/modify_seat-models.json.tmpl").read_text(),
            capture_output=True, text=True, check=True,
        ).stdout
        seed = subprocess.run(["sh", "-c", mod], input="", capture_output=True, text=True, check=True).stdout
        seed = subprocess.run(["sh", "-c", mod], input=seed, capture_output=True, text=True, check=True).stdout
        (self.home / ".config/agent-harness/seat-models.json").write_text(seed)
        shutil.copy2(ROOT / "dot_local/share/agent-harness/design-principles.md",
                     self.home / ".local/share/agent-harness/design-principles.md")
        seats_dest = self.home / ".local/share/agent-harness/seats"
        if not seats_dest.exists():
            seats_dest.symlink_to(ROOT / "dot_local/share/agent-harness/seats")
        seats_res = self.run_cmd([
            "node", "--experimental-strip-types", "--input-type=module", "-e",
            f"import {{ loadSeatModels }} from {json.dumps(str(ROOT / 'dot_local/share/agent-harness/seats/load-seat-models.ts'))}; console.log(JSON.stringify(loadSeatModels().reviewers.map(r => [r.name, r.model, r.instanceId])));",
        ])
        self.assertEqual(seats_res.returncode, 0, seats_res.stdout + seats_res.stderr)
        seats_list = json.loads(seats_res.stdout)
        accounts_list = [inst for _, _, inst in seats_list]
        models_map = {f"review-{sname}": smodel for sname, smodel, _ in seats_list}
        (self.home / ".local/share/agent-harness/workflow_clients/land-evidence.py").write_text(
            "import json, sys\n"
            f"ACCOUNTS = {json.dumps(accounts_list)}\n"
            f"MODELS = {json.dumps(models_map)}\n"
            "kind = sys.argv[1]\n"
            "if kind == 'project': print(json.dumps('proj-gitea-1'))\n"
            "elif kind == 'review-panel': print(json.dumps(ACCOUNTS))\n"
            "elif kind == 'review':\n"
            "    m = MODELS.get(sys.argv[3], '')\n"
            "    print(json.dumps({'model': m, 'executedModel': m}))\n"
            "elif kind == 'main': print(json.dumps('main-thread'))\n"
            "elif kind == 'history': print(json.dumps({'answer': None, 'pending': False, 'withdrawn': {}, 'unopened': []}))\n"
            "else: print(json.dumps(None))\n"
        )
        (self.home / ".local/share/steward-checks").mkdir(parents=True, exist_ok=True)
        (self.home / ".local/share/steward-checks/allowance-check.ts").write_text(
            f"console.log(JSON.stringify({{ accounts: {json.dumps(accounts_list)} }}));\n"
        )
        (self.bin / "t3").write_text(
            "#!/bin/sh\n"
            "if [ \"$1\" = workflow ] && [ \"$2\" = show ] && [ \"$3\" = run-land-wf-1 ]; then echo '{\"run\":{\"status\":\"running\",\"endedAt\":null,\"retired\":false}}'; exit 0; fi\n"
            "if [ \"$1\" = workflow ] && [ \"$2\" = show ] && [ \"$3\" = run-land-comb-1 ]; then echo '{\"run\":{\"status\":\"running\",\"endedAt\":null,\"retired\":false}}'; exit 0; fi\n"
            "if [ \"$1\" = workflow ] && [ \"$2\" = show ] && [ \"$3\" = run-rev-wf-1 ]; then echo '{\"run\":{\"status\":\"running\",\"endedAt\":null,\"retired\":false}}'; exit 0; fi\n"
            "if [ \"$1\" = workflow ] && [ \"$2\" = show ]; then echo '{\"run\":{\"status\":\"completed\",\"endedAt\":\"2026-12-29T00:00:00Z\",\"retired\":false}}'; exit 0; fi\n"
            "echo '{}'\n"
        )
        (self.bin / "t3").chmod(0o755)
        (self.bin / "plane-item").write_text("#!/bin/sh\nif [ \"$1\" = exists ]; then exit 0; fi\nif [ \"$1\" = show ]; then echo '{\"group\":\"started\"}'; exit 0; fi\nexit 0\n")
        (self.bin / "plane-item").chmod(0o755)

        wf_root = self.tmp / "wfroot-full"
        (wf_root / ".t3/workflows").mkdir(parents=True)
        (wf_root / ".local/share").mkdir(parents=True)
        shutil.copy2(ROOT / "dot_t3/workflows/land.ts", wf_root / ".t3/workflows/land.ts")
        shutil.copy2(ROOT / "dot_t3/workflows/review.ts", wf_root / ".t3/workflows/review.ts")
        (self.home / ".t3/workflows").mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / "dot_t3/workflows/decision.ts", self.home / ".t3/workflows/decision.ts")
        (wf_root / ".local/share/agent-harness").symlink_to(ROOT / "dot_local/share/agent-harness")

        # 1. Run the real review.ts T3.workflow handler on Gitea (writing 1.json and reviewer answers itself).
        # 2. Mark run-rev-wf-1 completed, then run the real land.ts T3.workflow handler on that exact review record.
        node_script = (
            "const handlers = {};\n"
            "const eff = run => ({ _run: run, [Symbol.iterator]() { const s = this; return (function*() { return yield s; })(); } });\n"
            "const runEff = async e => (e && e._run ? await e._run() : await e);\n"
            "const { lineKeys } = await import(" + json.dumps(str(wf_root / ".local/share/agent-harness/change/review.ts")) + ");\n"
            "const fs = await import('node:fs');\n"
            "const principles = fs.readFileSync(" + json.dumps(str(ROOT / "dot_local/share/agent-harness/design-principles.md")) + ", 'utf8');\n"
            "const allKeys = lineKeys(" + json.dumps(intent_obj) + ", principles);\n"
            "globalThis.T3 = {\n"
            "  workflow(n, _o, fn) { handlers[n] = fn; },\n"
            "  step(_n, a, b) { const x = b ?? a; return eff(() => runEff(typeof x === 'function' ? x() : x)); },\n"
            "  agent: { try(name, _opts) { return eff(async () => ({ outcome: 'done', thread: { threadId: 'th-' + name }, value: { findings: [], fits: true, fitsReason: '', rows: allKeys.map(key => ({ key, checked: 'checked on gitea' })) } })); } },\n"
            "};\n"
            "globalThis.Effect = {\n"
            "  promise: f => eff(() => f()),\n"
            "  all: (xs) => eff(async () => Promise.all(xs.map(runEff))),\n"
            "  gen: f => eff(async () => { const g = f(); let v; for (;;) { const r = g.next(v); if (r.done) return r.value; v = await runEff(r.value); } }),\n"
            "  fn: f => (...a) => globalThis.Effect.gen(() => f(...a)),\n"
            "};\n"
            "globalThis.Schema = { Struct: x => x, Array: x => x, String: 's', Number: 'n', Boolean: 'b', optionalKey: x => x, Literal: (...x) => x, Union: (...x) => x };\n"
            "await import(" + json.dumps(str(wf_root / ".t3/workflows/review.ts")) + ");\n"
            "await import(" + json.dumps(str(wf_root / ".t3/workflows/land.ts")) + ");\n"
            "const revOut = await runEff(handlers.review({ repo: 'cartwmic/budget-steward', project: 'proj-gitea-1', projectPath: process.cwd(), pr: 47, change_id: 'cid-rev' }, { id: 'run-rev-wf-1' }));\n"
            "const t3Bin = " + json.dumps(str(self.bin / "t3")) + ";\n"
            "fs.writeFileSync(t3Bin, fs.readFileSync(t3Bin, 'utf8').replace('run-rev-wf-1', 'run-rev-done'));\n"
            "const landOut = await runEff(handlers.land({ repo: 'cartwmic/budget-steward', project: 'proj-gitea-1', projectPath: process.cwd(), prs: [47], heads: [" + json.dumps(self.head_sha) + "], override: '', change_id: 'cid-wf' }, { id: 'run-land-wf-1' }));\n"
            "console.log(JSON.stringify({ revOut, landOut }));\n"
        )
        res = self.run_cmd(
            ["node", "--experimental-strip-types", "--input-type=module", "-e", node_script],
            extra_env={"GITEA_HOST": "gitea.internal.cartwmic.com", "CI_MAIN_STATUS_KGATE_LOG": str(kgate_log), "MERGE_GATE_WAIT_MS": "5000"},
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(data["revOut"]["outcome"], "reviewed", data)
        self.assertEqual(data["landOut"]["outcome"], "merged", data)
        self.assertEqual(len(self.gitea_state.posted_statuses), 1)
        self.assertEqual(self.gitea_state.posted_statuses[0][1], {"context": "land/reviewed", "state": "success"})
        self.assertTrue(self.gitea_state.pulls[47]["merged"])
        rev_dir = self.state_dir / "coordinator/reviews/cartwmic-budget-steward-47"
        self.assertTrue((rev_dir / "1.json").is_file())
        self.assertTrue((rev_dir / "2.json").is_file())

        # 3. Run an uninterrupted combined Gitea landing from start to finish: PR #53 is behind the newly merged main,
        # so land.ts synthesizes integration PR #54, merges #54, confirms parent+tree, and closes source PR #53.
        self.assertEqual(self.run_cmd(["git", "checkout", "-q", "-b", "feat/behind-main", self.main_sha]).returncode, 0)
        (self.work / "SECOND.md").write_text("second change\n")
        self.assertEqual(self.run_cmd(["git", "add", "SECOND.md"]).returncode, 0)
        self.assertEqual(self.run_cmd(["git", "commit", "-q", "-m", "feat: behind main"]).returncode, 0)
        self.assertEqual(self.run_cmd(["git", "push", "-q", "origin", "HEAD:refs/heads/feat/behind-main"]).returncode, 0)
        pr53_head = self.run_cmd(["git", "rev-parse", "HEAD"]).stdout.strip()
        self.gitea_state.git("update-ref", "refs/pull/53/head", pr53_head)
        new_main = self.gitea_state.main_sha()
        combined_tree = self.gitea_state.git("merge-tree", "--write-tree", new_main, pr53_head)
        with kgate_log.open("a") as fh:
            fh.write(json.dumps({"repo": "budget-steward", "tree": combined_tree, "ran": True, "cmd": "npm run typecheck && npm test", "exit": 0, "id": "job-comb"}) + "\n")
        self.gitea_state.pulls[53] = {
            "number": 53,
            "state": "open",
            "merged": False,
            "draft": False,
            "title": "feat: behind main",
            "body": f"Plane: AGENT-139\nIntent: {intent_sha}\nBuilder: gemini-4-neon\n",
            "html_url": f"http://{self.host}/cartwmic/budget-steward/pulls/53",
            "head": {"ref": "feat/behind-main", "sha": pr53_head, "repo": {"full_name": "cartwmic/budget-steward"}},
            "base": {"ref": "main", "sha": self.main_sha},
        }
        self.gitea_state.next_pr = 54
        (self.bin / "t3").write_text(
            "#!/bin/sh\n"
            "if [ \"$1\" = workflow ] && [ \"$2\" = show ] && [ \"$3\" = run-land-comb-1 ]; then echo '{\"run\":{\"status\":\"running\",\"endedAt\":null,\"retired\":false}}'; exit 0; fi\n"
            "if [ \"$1\" = workflow ] && [ \"$2\" = show ] && [ \"$3\" = run-rev-comb-1 ]; then echo '{\"run\":{\"status\":\"running\",\"endedAt\":null,\"retired\":false}}'; exit 0; fi\n"
            "if [ \"$1\" = workflow ] && [ \"$2\" = show ]; then echo '{\"run\":{\"status\":\"completed\",\"endedAt\":\"2026-12-29T00:00:00Z\",\"retired\":false}}'; exit 0; fi\n"
            "echo '{}'\n"
        )
        (self.bin / "t3").chmod(0o755)
        comb_script = (
            "const handlers = {};\n"
            "const eff = run => ({ _run: run, [Symbol.iterator]() { const s = this; return (function*() { return yield s; })(); } });\n"
            "const runEff = async e => (e && e._run ? await e._run() : await e);\n"
            "const { lineKeys } = await import(" + json.dumps(str(wf_root / ".local/share/agent-harness/change/review.ts")) + ");\n"
            "const fs = await import('node:fs');\n"
            "const principles = fs.readFileSync(" + json.dumps(str(ROOT / "dot_local/share/agent-harness/design-principles.md")) + ", 'utf8');\n"
            "const allKeys = lineKeys(" + json.dumps(intent_obj) + ", principles);\n"
            "globalThis.T3 = {\n"
            "  workflow(n, _o, fn) { handlers[n] = fn; },\n"
            "  step(_n, a, b) { const x = b ?? a; return eff(() => runEff(typeof x === 'function' ? x() : x)); },\n"
            "  agent: { try(name, _opts) { return eff(async () => ({ outcome: 'done', thread: { threadId: 'th-' + name }, value: { findings: [], fits: true, fitsReason: '', rows: allKeys.map(key => ({ key, checked: 'checked on gitea' })) } })); } },\n"
            "};\n"
            "globalThis.Effect = {\n"
            "  promise: f => eff(() => f()),\n"
            "  all: (xs) => eff(async () => Promise.all(xs.map(runEff))),\n"
            "  gen: f => eff(async () => { const g = f(); let v; for (;;) { const r = g.next(v); if (r.done) return r.value; v = await runEff(r.value); } }),\n"
            "  fn: f => (...a) => globalThis.Effect.gen(() => f(...a)),\n"
            "};\n"
            "globalThis.Schema = { Struct: x => x, Array: x => x, String: 's', Number: 'n', Boolean: 'b', optionalKey: x => x, Literal: (...x) => x, Union: (...x) => x };\n"
            "await import(" + json.dumps(str(wf_root / ".t3/workflows/review.ts")) + ");\n"
            "await import(" + json.dumps(str(wf_root / ".t3/workflows/land.ts")) + ");\n"
            "const revOut = await runEff(handlers.review({ repo: 'cartwmic/budget-steward', project: 'proj-gitea-1', projectPath: process.cwd(), pr: 53, change_id: 'cid-rev-c' }, { id: 'run-rev-comb-1' }));\n"
            "const t3Bin = " + json.dumps(str(self.bin / "t3")) + ";\n"
            "fs.writeFileSync(t3Bin, fs.readFileSync(t3Bin, 'utf8').replace('run-rev-comb-1', 'run-rev-comb-done'));\n"
            "const landOut = await runEff(handlers.land({ repo: 'cartwmic/budget-steward', project: 'proj-gitea-1', projectPath: process.cwd(), prs: [53], heads: [" + json.dumps(pr53_head) + "], override: '', change_id: 'cid-comb' }, { id: 'run-land-comb-1' }));\n"
            "console.log(JSON.stringify({ revOut, landOut }));\n"
        )
        res_comb = self.run_cmd(
            ["node", "--experimental-strip-types", "--input-type=module", "-e", comb_script],
            extra_env={"GITEA_HOST": "gitea.internal.cartwmic.com", "CI_MAIN_STATUS_KGATE_LOG": str(kgate_log), "MERGE_GATE_WAIT_MS": "5000"},
        )
        self.assertEqual(res_comb.returncode, 0, res_comb.stdout + res_comb.stderr)
        comb_data = json.loads(res_comb.stdout)
        self.assertEqual(comb_data["revOut"]["outcome"], "reviewed", comb_data)
        self.assertEqual(comb_data["landOut"]["outcome"], "merged", comb_data)
        self.assertTrue(self.gitea_state.pulls[54]["merged"], "uninterrupted combined landing must merge integration PR #54")
        self.assertEqual(self.gitea_state.pulls[53]["state"], "closed", "uninterrupted combined landing must close source PR #53")

        # 4. Verify interrupted combined-merge resume: failed close is logged in actions.jsonl, and retry closes source PR #51.
        merge_sha = self.gitea_state.pulls[47]["merge_commit_sha"]
        self.gitea_state.pulls[51] = {
            "number": 51,
            "state": "open",
            "merged": False,
            "draft": False,
            "title": "feat: combined source PR",
            "body": f"Plane: AGENT-139\nIntent: {intent_sha}\nBuilder: gemini-4-neon\n",
            "html_url": f"http://{self.host}/cartwmic/budget-steward/pulls/51",
            "head": {"ref": "docs/coordinator-relay-route", "sha": self.head_sha, "repo": {"full_name": "cartwmic/budget-steward"}},
            "base": {"ref": "main", "sha": self.main_sha},
        }
        self.gitea_state.pulls[52] = {
            "number": 52,
            "state": "closed",
            "merged": True,
            "draft": False,
            "title": "Land #51",
            "body": "Integrates #51\n\nPlane: AGENT-139\n",
            "html_url": f"http://{self.host}/cartwmic/budget-steward/pulls/52",
            "head": {"ref": "land/run-int-resume", "sha": self.head_sha, "repo": {"full_name": "cartwmic/budget-steward"}},
            "base": {"ref": "main", "sha": self.main_sha},
            "merge_commit_sha": merge_sha,
        }
        actions_log = self.state_dir / "coordinator/actions.jsonl"
        sending_row = {
            "ts": "2026-12-29T00:00:00Z", "change_id": "cid-res", "action": "land", "stage": "merge",
            "outcome": "sending", "run": "run-int-resume", "repo": "cartwmic/budget-steward",
            "pr": 52, "base": self.main_sha, "head": self.head_sha, "tree": self.head_tree,
            "pins": [{"pr": 51, "head": self.head_sha, "title": "feat: combined source PR", "plane": "AGENT-139", "left": "", "caused": None}],
            "override": None,
        }
        with actions_log.open("a") as fh:
            fh.write(json.dumps(sending_row) + "\n")
        resume_script = (
            "const handlers = {};\n"
            "const eff = run => ({ _run: run, [Symbol.iterator]() { const s = this; return (function*() { return yield s; })(); } });\n"
            "const runEff = async e => (e && e._run ? await e._run() : await e);\n"
            "globalThis.T3 = {\n"
            "  workflow(n, _o, fn) { handlers[n] = fn; },\n"
            "  step(_n, a, b) { const x = b ?? a; return eff(() => runEff(typeof x === 'function' ? x() : x)); },\n"
            "};\n"
            "globalThis.Effect = {\n"
            "  promise: f => eff(() => f()),\n"
            "  gen: f => eff(async () => { const g = f(); let v; for (;;) { const r = g.next(v); if (r.done) return r.value; v = await runEff(r.value); } }),\n"
            "  fn: f => (...a) => globalThis.Effect.gen(() => f(...a)),\n"
            "};\n"
            "globalThis.Schema = { Struct: x => x, Array: x => x, String: 's', Number: 'n', Boolean: 'b', optionalKey: x => x };\n"
            "await import(" + json.dumps(str(wf_root / ".t3/workflows/land.ts")) + ");\n"
            "const out = await runEff(handlers.land({ repo: 'cartwmic/budget-steward', project: 'proj-gitea-1', projectPath: process.cwd(), prs: [51], heads: [" + json.dumps(self.head_sha) + "], override: '', change_id: 'cid-res' }, { id: 'run-int-resume' }));\n"
            "console.log(JSON.stringify(out));\n"
        )
        # First resume: inject 500 on PATCH /pulls/51 -> close-gitea-sources error is logged, in summary, and in coordinator message.
        sent_log = self.tmp / "t3-sent.log"
        t3_stub = (
            "#!/bin/sh\n"
            f"if [ \"$1\" = thread ] && [ \"$2\" = send ]; then cat >> {json.dumps(str(sent_log))}; echo '' >> {json.dumps(str(sent_log))}; exit 0; fi\n"
            "if [ \"$1\" = workflow ] && [ \"$2\" = show ]; then echo '{\"run\":{\"status\":\"completed\",\"endedAt\":\"2026-12-29T00:00:00Z\",\"retired\":false}}'; exit 0; fi\n"
            "echo '{}'\n"
        )
        for t3_path in (self.bin / "t3", self.home / ".local/bin/t3"):
            t3_path.write_text(t3_stub)
            t3_path.chmod(0o755)
        self.gitea_state.fail_patch_prs.add(51)
        res_fail = self.run_cmd(
            ["node", "--experimental-strip-types", "--input-type=module", "-e", resume_script],
            extra_env={"GITEA_HOST": "gitea.internal.cartwmic.com", "CI_MAIN_STATUS_KGATE_LOG": str(kgate_log), "T3CODE_THREAD_ID": "coord-thread-1"},
        )
        self.assertEqual(res_fail.returncode, 0, res_fail.stdout + res_fail.stderr)
        self.assertIn("Could not close merged Gitea source PR(s): #51", json.loads(res_fail.stdout)["summary"])
        self.assertTrue(sent_log.is_file(), "tell-coordinator must send merge message via t3 thread send")
        self.assertIn("Could not close merged Gitea source PR(s): #51", sent_log.read_text(), "coordinator merge message must include failed source-PR close note")
        self.assertEqual(self.gitea_state.pulls[51]["state"], "open")
        log_rows = [json.loads(line) for line in actions_log.read_text().splitlines() if line.strip()]
        close_errors = [r for r in log_rows if r.get("run") == "run-int-resume" and r.get("step") == "close-gitea-sources" and r.get("outcome") == "refused"]
        self.assertTrue(close_errors, f"failed source PR close must be logged in actions.jsonl: {log_rows}")
        # Second resume after transient failure clears: journaled step retries and closes source PR #51.
        self.gitea_state.fail_patch_prs.discard(51)
        res_ok = self.run_cmd(
            ["node", "--experimental-strip-types", "--input-type=module", "-e", resume_script],
            extra_env={"GITEA_HOST": "gitea.internal.cartwmic.com", "CI_MAIN_STATUS_KGATE_LOG": str(kgate_log)},
        )
        self.assertEqual(res_ok.returncode, 0, res_ok.stdout + res_ok.stderr)
        self.assertEqual(self.gitea_state.pulls[51]["state"], "closed", "interrupted combined-merge resume must close source PR #51")


if __name__ == "__main__":
    unittest.main()
