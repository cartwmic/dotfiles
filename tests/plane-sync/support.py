"""Fakes for the plane-sync tests: a Plane server, a `gh` command, a TickTick server, and a runner that starts plane-sync the way the timer does.

Nothing here touches the network, 1Password or a real account. Every fake records what it was asked, so the read-only test can assert that the upstream fakes saw no write.
"""
import io
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/support"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import fake_gh  # noqa: E402
import old_suite  # noqa: E402

LIB = ROOT / "dot_local/share/plane-sync"
SCRIPT = ROOT / "dot_local/bin/executable_plane-sync"
FAKE_GH = Path(__file__).with_name("fake_gh.py")

_CONTRACT_RAN = False
_CLI_MOD = None
_GH_MOD = None


def _load_cli():
    global _CLI_MOD, _GH_MOD
    if _CLI_MOD is None:
        if str(LIB) not in sys.path:
            sys.path.insert(0, str(LIB))
        import plane_sync_cli
        import plane_sync_github
        _CLI_MOD = plane_sync_cli
        _GH_MOD = plane_sync_github
    return _CLI_MOD, _GH_MOD


def _run_fake_gh_inproc(argv):
    old_argv = sys.argv
    old_out, old_err = sys.stdout, sys.stderr
    out_buf, err_buf = io.StringIO(), io.StringIO()
    try:
        sys.argv = list(argv)
        sys.stdout = out_buf
        sys.stderr = err_buf
        try:
            fake_gh.main()
            rc = 0
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 1
        return subprocess.CompletedProcess(argv, int(rc or 0), out_buf.getvalue(), err_buf.getvalue())
    finally:
        sys.argv = old_argv
        sys.stdout, sys.stderr = old_out, old_err

STATES = [("Backlog", "backlog"), ("Todo", "unstarted"), ("In Progress", "started"), ("Done", "completed"), ("Cancelled", "cancelled")]


class Project:
    def __init__(self, ident):
        self.id = "proj-" + ident.lower()
        self.ident = ident
        self.states = [{"id": "st-%s-%s" % (ident, g), "name": n, "group": g} for n, g in STATES]
        self.labels = []
        self.issues = []
        self.links = []
        self.comments = []
        self.seq = 0

    def state(self, group):
        return next(s["id"] for s in self.states if s["group"] == group)


class FakePlane:
    """Plane CE 1.5.1 as far as plane-sync uses it. Modes: rewrite_html (Plane re-serialises description_html), hidden_mode (`list-omits-archived+409`: archived issues
    are left out of the list and a create for their key answers 409), throttle (answer the first N requests with 429)."""

    def __init__(self, idents=("GH", "TT", "AGENT"), rewrite_html=True, hidden_mode=False, throttle=0, retry_after="0", reset="0"):
        self.projects = {i: Project(i) for i in idents}
        self.rewrite_html, self.hidden_mode, self.throttle, self.retry_after, self.reset = rewrite_html, hidden_mode, throttle, retry_after, reset
        self.requests = []
        self.lock = threading.Lock()
        # fault hooks: fail_create (set of external ids answered 500 on create), readback (None | "404" | "500" | "marker" | "dict-wrong-id" | "dict-wrong-source" |
        # "results-wrong-id" | "results-wrong-source" | "archive": how the lookup by external id lies), fail_label_patch (a PATCH holding only `labels` answers 500)
        self.fail_create, self.readback, self.fail_label_patch = set(), None, False
        self.no_new_labels = False   # an ordinary member of the project: creating a label answers 403
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def respond(self, status, body=None, headers=()):
                raw = json.dumps(body).encode() if body is not None else b""
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("X-RateLimit-Remaining", "59")
                for k, v in headers:
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(raw)

            def do_any(self, method):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length)) if length else None
                with fake.lock:
                    fake.requests.append((method, self.path, body))
                    if fake.throttle > 0:
                        fake.throttle -= 1
                        return self.respond(429, {"detail": "slow down"}, [("Retry-After", fake.retry_after)] if fake.retry_after is not None else [("X-RateLimit-Reset", fake.reset)])
                    status, out = fake.handle(method, self.path, body)
                self.respond(status, out)

            def do_GET(self):
                self.do_any("GET")

            def do_POST(self):
                self.do_any("POST")

            def do_PATCH(self):
                self.do_any("PATCH")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    # -- the API ----------------------------------------------------------------------------------------------------------------------------------------

    def handle(self, method, path, body):
        parsed = urlparse(path)
        parts = [p for p in parsed.path.split("/") if p]
        # api v1 workspaces personal projects [pid [tail...]]
        if parts[:4] != ["api", "v1", "workspaces", "personal"] or len(parts) < 5 or parts[4] != "projects":
            return 404, {"detail": "no"}
        if len(parts) == 5:
            return 200, {"results": [{"id": p.id, "identifier": p.ident, "name": p.ident} for p in self.projects.values()]}
        project = next((p for p in self.projects.values() if p.id == parts[5]), None)
        if project is None:
            return 404, {}
        tail = parts[6:]
        query = parse_qs(parsed.query)
        if tail == ["states"]:
            return 200, {"results": project.states}
        if tail == ["labels"]:
            if method == "POST":
                if self.no_new_labels:
                    return 403, {"detail": "You do not have permission to perform this action."}
                label = {"id": "lb-%d" % (len(project.labels) + 1), "name": body["name"]}
                project.labels.append(label)
                return 201, label
            return 200, {"results": project.labels, "next_page_results": False}
        if tail == ["issues"]:
            if method == "POST":
                if body.get("external_id") in self.fail_create:
                    return 500, {"error": "boom"}
                return self.create(project, body)
            if query.get("external_id"):
                if self.readback:
                    return self.lying_readback(project, query)
                # Plane CE 1.5.1 (probed 2026-12-04): the one item with this external source and id, archived ones included (`archived_at` set), else 404.
                found = next((i for i in project.issues if i.get("external_source") == (query.get("external_source") or [None])[0]
                              and i.get("external_id") == query["external_id"][0]), None)
                return (200, found) if found else (404, {"error": "The requested resource does not exist."})
            return self.listing(project, query)
        if len(tail) >= 2 and tail[0] == "issues":
            issue = next((i for i in project.issues if i["id"] == tail[1]), None)
            if issue is None:
                return 404, {}
            if len(tail) == 2:
                if method == "PATCH":
                    if self.fail_label_patch and list(body) == ["labels"]:
                        return 500, {"error": "boom"}
                    for k, v in body.items():
                        issue[k] = self.rewrite(v) if k == "description_html" else v
                    return 200, issue
                return 200, issue
            if tail[2] == "links":
                project.links.append((issue["id"], body))
                return 201, {"id": "ln-%d" % len(project.links)}
            if tail[2] == "comments":
                project.comments.append((issue["id"], body))
                return 201, {"id": "cm-%d" % len(project.comments)}
        return 404, {}

    def lying_readback(self, project, query):
        """The lookup by external id answers wrongly in the way self.readback names (a test hook)."""
        mode = self.readback
        if mode in ("404", "500"):
            return int(mode), {"error": "x"}
        found = next((i for i in project.issues if i.get("external_id") == query["external_id"][0]), None)
        if found is None:
            return 404, {}
        found = dict(found)
        if mode == "marker":
            found["description_html"] = "<p>plane-sync:v1:%s</p>" % ("f" * 16)
        elif mode == "archive":
            found["archived_at"] = "2026-12-08T00:00:00Z"
        elif mode.endswith("wrong-id"):
            found["external_id"] = "someone-else"
        elif mode.endswith("wrong-source"):
            found["external_source"] = "github"
        return 200, ({"results": [found]} if mode.startswith("results") else found)

    def rewrite(self, text):
        return re.sub(r"<p>", '<p class="editor-paragraph-block">', text) if self.rewrite_html and isinstance(text, str) else text

    def create(self, project, body):
        dup = next((i for i in project.issues if i.get("external_source") == body.get("external_source") and i.get("external_id") == body.get("external_id")
                    and body.get("external_id")), None)
        if dup is not None:
            return 409, {"error": "Issue with the same external id and external source already exists", "id": dup["id"]}
        project.seq += 1
        issue = {"id": "is-%s-%d" % (project.ident, project.seq), "sequence_id": project.seq, "name": body["name"], "description_html": self.rewrite(body.get("description_html", "")),
                 "state": body.get("state") or project.state("backlog"), "labels": list(body.get("labels") or []), "external_source": body.get("external_source"),
                 "external_id": body.get("external_id"), "archived_at": None}
        project.issues.append(issue)
        return 201, issue

    def listing(self, project, query):
        visible = [i for i in project.issues if not (self.hidden_mode and i.get("archived_at"))]
        offset = int((query.get("cursor") or ["0"])[0].split(":")[0] or 0)
        size = int((query.get("per_page") or ["100"])[0])
        page = visible[offset:offset + size]
        more = offset + size < len(visible)
        return 200, {"results": page, "next_cursor": str(offset + size), "next_page_results": more}

    # -- helpers for tests -------------------------------------------------------------------------------------------------------------------------------

    def issues(self, ident):
        return self.projects[ident].issues

    def by_key(self, ident, key, source="github"):
        return next((i for i in self.projects[ident].issues if i["external_id"] == key and i["external_source"] == source), None)

    def writes(self):
        return [r for r in self.requests if r[0] != "GET"]

    def set_group(self, ident, key, group, source="github"):
        issue = self.by_key(ident, key, source)
        issue["state"] = self.projects[ident].state(group)

    def group(self, ident, key, source="github"):
        issue = self.by_key(ident, key, source)
        return next(s["group"] for s in self.projects[ident].states if s["id"] == issue["state"])

    def label_names(self, ident, key, source="github"):
        project = self.projects[ident]
        issue = self.by_key(ident, key, source)
        names = {l["id"]: l["name"] for l in project.labels}
        return {names[i] for i in issue["labels"]}


class FakeTickTick:
    """The TickTick Open API reads plane-sync uses. world: projects [{id,name}], data {pid: [task]}, tasks {"pid/tid": task}, inbox_tasks (the literal-inbox project, or None)."""

    def __init__(self, token="tok-1", accepted_tokens=None):
        self.accepted = set(accepted_tokens or [token])
        self.world = {"projects": [], "data": {}, "tasks": {}, "inbox": None, "hide_inbox_literal": False, "complete_status": None}
        self.requests = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def send(self, status, body=None):
                raw = json.dumps(body).encode() if body is not None else b""
                self.send_response(status)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                fake.requests.append(("GET", self.path, self.headers.get("Authorization")))
                auth = self.headers.get("Authorization", "")
                if not auth.startswith("Bearer ") or auth[7:] not in fake.accepted:
                    return self.send(401, {"error": "unauthorized"})
                status, body = fake.handle(self.path)
                self.send(status, body)

            def do_POST(self):
                fake.requests.append(("POST", self.path, self.headers.get("Authorization")))
                auth = self.headers.get("Authorization", "")
                if not auth.startswith("Bearer ") or auth[7:] not in fake.accepted:
                    return self.send(401, {"error": "unauthorized"})
                status, body = fake.complete(self.path)
                self.send(status, body)

            def do_PUT(self):
                fake.requests.append((self.command, self.path, None))
                self.send(405, {})

            do_DELETE = do_PATCH = do_PUT

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def complete(self, path):
        """POST /open/v1/project/{pid}/task/{tid}/complete: marks the task status 2 and drops it from the undone list. Anything else is 404."""
        parts = [p for p in path.split("/") if p]
        if len(parts) != 7 or parts[:3] != ["open", "v1", "project"] or parts[4] != "task" or parts[6] != "complete":
            return 404, {}
        return self.complete_task(parts[3], parts[5])

    def complete_task(self, pid, tid):
        w = self.world
        if w.get("complete_status"):
            return w["complete_status"], {}
        for tasks in [w["data"].get(pid)] + ([w["inbox"]] if pid in ("inbox", "inbox123") else []):
            for t in list(tasks or []):
                if t["id"] == tid:
                    t["status"] = 2
                    tasks.remove(t)
                    w["tasks"]["%s/%s" % (pid, tid)] = t
                    return 200, {}
        return 404, {}

    def handle(self, path):
        parts = [p for p in path.split("/") if p]
        w = self.world
        if parts[:2] != ["open", "v1"]:
            return 404, {}
        rest = parts[2:]
        if rest == ["project"]:
            return 200, w["projects"]
        if len(rest) == 3 and rest[0] == "project" and rest[2] == "data":
            pid = rest[1]
            if pid == "inbox":
                return (404, {}) if w["inbox"] is None or w["hide_inbox_literal"] else (200, {"project": {"id": "inbox123"}, "tasks": w["inbox"]})
            if pid == "inbox123" and w["inbox"] is not None:
                return 200, {"project": {"id": "inbox123"}, "tasks": w["inbox"]}
            if pid in w["data"]:
                return 200, {"project": {"id": pid}, "tasks": w["data"][pid]}
            return 404, {}
        if len(rest) == 4 and rest[0] == "project" and rest[2] == "task":
            task = w["tasks"].get("%s/%s" % (rest[1], rest[3]))
            return (200, task) if task else (404, {})
        return 404, {}


def task(tid, title="a task", project="p1", status=0, **more):
    return dict({"id": tid, "projectId": project, "title": title, "content": "", "status": status, "tags": []}, **more)


def gh_issue(number, title="an issue", body="", labels=(), state="OPEN", reason=None, created="2026-01-01T00:00:00Z", updated="2026-01-02T00:00:00Z", repo=None):
    return {"id": "I_%s_%d" % ((repo or "r").replace("/", "_"), number), "number": number, "title": title, "body": body, "state": state, "stateReason": reason,
            "url": "https://github.com/%s/issues/%d" % (repo or "o/r", number), "createdAt": created, "updatedAt": updated, "labels": list(labels)}


class FakeGh:
    """A fake `gh` (tests/plane-sync/fake_gh.py) reading a JSON world and appending every argv to a log. world keys: repos [{nameWithOwner, issues:[graphql issue]}],
    repo_info {name: {...} | None}, rest_issues {"o/r#n": {rest issue} | None}, projects [...], fail {"contains": text, "code": n}, node_exists {id: bool}."""

    def __init__(self, tmp):
        self.dir = Path(tmp)
        self.world_path = self.dir / "gh-world.json"
        self.log_path = self.dir / "gh-log.jsonl"
        self.bin = self.dir / "gh"
        self.bin.write_text("#!%s\nimport sys\nsys.path.insert(0, %r)\nimport fake_gh\nfake_gh.main()\n" % (sys.executable, str(FAKE_GH.parent)))
        self.bin.chmod(0o755)
        self.world = {"repos": [], "repo_info": {}, "rest_issues": {}, "projects": [], "fail": None, "node_exists": {}}
        self.save()

    def save(self):
        self.world_path.write_text(json.dumps(self.world))

    def calls(self):
        if not self.log_path.exists():
            return []
        return [json.loads(l) for l in self.log_path.read_text().splitlines()]

    def env(self):
        return {"PLANE_SYNC_GH_BIN": str(self.bin), "FAKE_GH_WORLD": str(self.world_path), "FAKE_GH_LOG": str(self.log_path)}

    def add_repo(self, name, issues):
        self.world["repos"].append({"nameWithOwner": name, "issues": issues})
        self.save()


class Env:
    """One test's world: a temp dir, the fakes, the environment the CLI runs in. `run(*args)` starts plane-sync as a subprocess and returns (exit, stdout, stderr)."""

    def __init__(self, plane=None, tick=None, gh=True, approvals=None, extra_env=None):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.plane = plane or FakePlane()
        self.tick = tick
        self.gh = FakeGh(self.dir) if gh else None
        self.log = self.dir / "state/plane-sync.jsonl"
        self.approvals = self.dir / "approvals.yaml"
        self.approvals.write_text(approvals if approvals is not None else "version: 1\nschedules:\n  plane-sync:\n    kind: systemd-user-timer\n    enabled: true\n    hosts: [testhost]\n    approved_by: michael\n    approved_at: '2026-12-02'\n")
        self.extra = dict(extra_env or {})

    def env(self, **more):
        e = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.dir / "home"), "XDG_STATE_HOME": str(self.dir / "xdg"), "PLANE_SYNC_LIB": str(LIB),
             "PLANE_BASE_URL": self.plane.url, "PLANE_API_KEY": "test-key", "PLANE_SYNC_LOG": str(self.log), "PLANE_SYNC_LOCK": str(self.dir / "state/plane-sync.lock"),
             "PLANE_SYNC_PACE_RPM": "0", "PLANE_SYNC_APPROVALS": str(self.approvals), "STEWARD_HOSTNAME": "testhost", "PLANE_SYNC_TICKTICK_TOKEN": "",
             "PLANE_SYNC_OP_HELPER": "/nonexistent-op-helper", "PLANE_SYNC_TICKTICK_COMPLETE": "0"}   # completion is off unless a test turns it on
        if self.gh:
            e.update(self.gh.env())
        if self.tick:
            e.update({"PLANE_SYNC_TICKTICK_BASE": self.tick.url, "PLANE_SYNC_TICKTICK_TOKEN": "tok-1", "PLANE_SYNC_TICKTICK_INBOX": ""})
        e.update(self.extra)
        e.update(more)
        return {k: v for k, v in e.items() if v is not None}   # a None value removes the variable

    def run(self, *args, timeout=120, **env):
        global _CONTRACT_RAN
        run_env = self.env(**env)
        if old_suite.OLD or not _CONTRACT_RAN or threading.current_thread() is not threading.main_thread():
            _CONTRACT_RAN = True
            done = subprocess.run([sys.executable, "-I", str(SCRIPT), *args], capture_output=True, text=True, env=run_env, timeout=timeout)
            return done.returncode, done.stdout, done.stderr
        cli, gh_mod = _load_cli()
        real_run = subprocess.run
        gh_bin = str(self.gh.bin) if self.gh else None

        def patched_run(argv, *rargs, **rkw):
            if gh_bin and argv and str(argv[0]) == gh_bin:
                return _run_fake_gh_inproc(argv)
            return real_run(argv, *rargs, **rkw)

        old_env = dict(os.environ)
        old_out, old_err = sys.stdout, sys.stderr
        old_sigterm = signal.getsignal(signal.SIGTERM)
        out_buf, err_buf = io.StringIO(), io.StringIO()
        try:
            os.environ.clear()
            os.environ.update(run_env)
            sys.stdout, sys.stderr = out_buf, err_buf
            with mock.patch.object(gh_mod.subprocess, "run", side_effect=patched_run):
                try:
                    rc = cli.main(list(args))
                except SystemExit as exc:
                    rc = exc.code if isinstance(exc.code, int) else 1
            return int(rc or 0), out_buf.getvalue(), err_buf.getvalue()
        finally:
            signal.signal(signal.SIGTERM, old_sigterm)
            sys.stdout, sys.stderr = old_out, old_err
            os.environ.clear()
            os.environ.update(old_env)

    def lines(self):
        return [json.loads(l) for l in self.log.read_text().splitlines()] if self.log.exists() else []

    def last(self):
        return self.lines()[-1]

    def close(self):
        self.plane.close()
        if self.tick:
            self.tick.close()
        self.tmp.cleanup()


def rest_issue(repo, number, state="open", reason=None, title="an issue", body="", labels=(), created="2026-01-01T00:00:00Z", updated="2026-01-02T00:00:00Z"):
    """The REST shape of an issue, as `gh api repos/o/r/issues/N` answers it."""
    return {"number": number, "title": title, "body": body, "state": state, "state_reason": reason, "html_url": "https://github.com/%s/issues/%d" % (repo, number),
            "repository_url": "https://api.github.com/repos/%s" % repo, "created_at": created, "updated_at": updated, "labels": [{"name": l} for l in labels]}
