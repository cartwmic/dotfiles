"""The status page's feed, driven the way the scheduler will run it: `feed.py --once` as a process with standard input closed, a fake ledger (its `view --json`), a fake
`gh`, a fake /proc and a local server standing in for the page service's storage. Everything here is made up. The ledger's own rules (which ask is a need, which lead is running)
belong to the ledger view and are tested there; this file tests what the feed does with the lines the views give it.

Run: python3 -I tests/status-page/test_feed.py
"""
import atexit
import datetime
import fcntl
import http.client
import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import inproc  # noqa: E402  (feed.py's later runs call it in this process: tests/support/inproc.py)

TESTS_HOME = Path.home() / ".cache" / "status-page-tests"  # test folders live in the home folder, not in /tmp (a shared volume with a limit)
TESTS_HOME.mkdir(parents=True, exist_ok=True)
SCRATCH = Path(tempfile.mkdtemp(prefix="status-page-test-", dir=TESTS_HOME))
atexit.register(shutil.rmtree, SCRATCH, True)
SKILL = Path(__file__).resolve().parents[2] / "dot_local/share/agent-harness/canonical/skills/status-page"
sys.path.insert(0, str(SKILL / "scripts"))
sys.dont_write_bytecode = True
import views as views_module  # noqa: E402

NOW = datetime.datetime.now(datetime.timezone.utc)


_IN_PROCESS = threading.RLock()  # views.py reads each view in its own thread; a call run here swaps the process's stdout and environment, so one at a time


def _fake_run(real_run):
    """subprocess.run for feed.py's own ledger, gh and views calls: a made-up script from the rig runs in this process (tests/support/inproc.py); anything else really runs.
    A made-up script told to sleep (a `.sleep` file in the rig's folder) is started for real, so the timeout it is meant to hit can fire."""
    def run(argv, *args, **kw):
        env = kw.get("env") or os.environ
        path = argv[0] if "/" in argv[0] else shutil.which(argv[0], path=env.get("PATH"))
        if not path or not path.startswith(str(SCRATCH)) or any(Path(env["FAKE_FIX"]).glob("*.sleep")):
            return real_run(argv, *args, **kw)
        with _IN_PROCESS:
            return inproc.run_script(path, *argv[1:], env=env)
    return run


def iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def stamp(delta=datetime.timedelta()):
    return (NOW - delta).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def read_stamp(delta=datetime.timedelta()):
    """The read time of a snapshot made now: a snapshot older than three minutes is stale, and a test can run longer than that."""
    return (datetime.datetime.now(datetime.timezone.utc) - delta).strftime("%Y-%m-%dT%H:%M:%SZ")


# The `ledger` command: `view --json` prints the file view.json (or fails when there is none, or says what view.exit says); every call is noted in calls.
FAKE_VIEW = '''#!%(py)s
import json, os, sys
fix = os.environ["FAKE_FIX"]
open(os.path.join(fix, "calls-" + os.path.basename(sys.argv[0])), "a").write(" ".join(sys.argv[1:]) + "\\n")
name = os.path.basename(sys.argv[0])
if sys.argv[1:] != ["view", "--json"]:
    print("unknown command", file=sys.stderr); sys.exit(2)
path = os.path.join(fix, name + "-view.json")
if os.path.exists(path + ".sleep"):
    import time; time.sleep(float(open(path + ".sleep").read()))
if not os.path.exists(path):
    print(name + ": cannot open the database", file=sys.stderr); sys.exit(1)
sys.stdout.write(open(path).read())
'''
# The kit's `views` command, as far as the feed uses it: --source command:ID:PROGRAM [ARG ...] ... --timeout-ms N, one JSON document out.
FAKE_COMPOSER = '''#!%(py)s
import json, os, subprocess, sys, datetime
fix = os.environ["FAKE_FIX"]
open(os.path.join(fix, "composer-calls"), "a").write(json.dumps(sys.argv[1:]) + "\\n")
mode = open(os.path.join(fix, "composer-mode")).read().strip() if os.path.exists(os.path.join(fix, "composer-mode")) else "ok"
if mode == "exit": print("views: no --source given", file=sys.stderr); sys.exit(1)
if mode == "junk": print("not json"); sys.exit(0)
sources, args = [], sys.argv[1:]
i = 0
while i < len(args):
    if args[i] == "--source": sources.append([args[i + 1].split(":", 2)[1], args[i + 1].split(":", 2)[2]]); i += 2
    elif args[i] == "--timeout-ms": i += 2
    else: sources[-1].append(args[i]); i += 1
out = []
for id_, *cmd in sources:
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode == 0:
        out.append(json.loads(r.stdout))
    else:
        out.append({"view": id_, "title": id_, "read_at": datetime.datetime.now(datetime.timezone.utc).strftime("%%Y-%%m-%%dT%%H:%%M:%%SZ"), "ok": False, "error": "exit %%d" %% r.returncode, "lines": []})
print(json.dumps({"read_at": "now", "views": out}))
'''
FAKE_GH = '''#!%(py)s
import json, os, sys
fix = os.environ["FAKE_FIX"]
open(os.path.join(fix, "gh-calls"), "a").write(" ".join(sys.argv[1:]) + "\\n")
key = " ".join(sys.argv[1:4]) if sys.argv[1] != "api" else sys.argv[2]
state = json.load(open(os.path.join(fix, "gh.json"))).get(key)
if state is None:
    print("gh: Not Found (HTTP 404)" if sys.argv[1] == "api" else "gh: boom", file=sys.stderr); sys.exit(1)
if state == "BROKEN":
    print("gh: server error", file=sys.stderr); sys.exit(1)
print(json.dumps({"state": state}))
'''


class Storage(http.server.ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.pages, self.writes, self.down = {}, 0, set()

    @property
    def data(self):
        return self.pages.setdefault("page1", {})


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        s, page = self.server, self.path.split("/")[3]
        if "all" in s.down or page in s.down:
            self.send_response(500), self.end_headers()
            return
        assert body["shared"] is True, "the feed must use the shared scope"
        data = s.pages.setdefault(page, {})
        if body["op"] == "set":
            data[body["key"]] = body["value"]
            s.writes += 1
            out = {"key": body["key"], "shared": True, "value": body["value"]}
        elif body["op"] == "get":
            out = {"key": body["key"], "shared": True, "value": data.get(body["key"])}
        elif body["op"] == "delete":
            data.pop(body["key"], None)
            out = {"key": body["key"], "shared": True}
        else:
            out = {"keys": sorted(k for k in data if k.startswith(body["prefix"])), "prefix": body["prefix"], "shared": True}
        raw = json.dumps(out).encode()
        self.send_response(200), self.send_header("Content-Length", str(len(raw))), self.end_headers()
        self.wfile.write(raw)


def vline(key, kind="know", **kw):
    """A line as a view gives it."""
    return {"key": key, "kind": kind, "ws": "ws", "time": "10:00", "title": f"Title of {key}", "detail": "", "tag": "reported", "source": f"Source of {key}", "rev": f"rev-{key}", **kw}


def ask(n, kind="need", **kw):
    return vline(f"ledger:ask:{n}", kind, **{"title": f"Question {n}?", "detail": f"Recommendation {n}.", "tag": "seen", "link_label": "Open the ask", "link_url": f"https://pages.example/a/{n}", **kw})


def pr(n, repo="o/r"):
    return {"type": "pr", "value": f"{repo}#{n}"}


def olrow(i, kind="done", ref=None, view="ledger"):
    """An owner line as the ledger view gives it: a pull request, issue or tag reference is a link the feed reads from GitHub."""
    line = vline(f"{view}:ol:{i}", kind, title=f"Sentence {i}.", source="The lead's report; not read from GitHub by this view")
    if ref and ref["type"] in ("pr", "issue"):
        repo, n = ref["value"].split("#")
        line.update(link_label=f"Open {'pull request' if ref['type'] == 'pr' else 'issue'} {n}", link_url=f"https://github.com/{repo}/{'pull' if ref['type'] == 'pr' else 'issues'}/{n}")
    elif ref and ref["type"] == "tag":
        repo, tag = ref["value"].split("@")
        line.update(link_label=f"Open release {tag}", link_url=f"https://github.com/{repo}/releases/tag/{tag}")
    return line


def snap(lines, view="ledger", **kw):
    return {"view": view, "title": view.capitalize(), "read_at": read_stamp(), "ok": True, "lines": lines, **kw}


class Rig:
    def __init__(self):
        self.dir = Path(tempfile.mkdtemp(dir=SCRATCH))
        self.fix, self.state, self.home = self.dir / "fix", self.dir / "state", self.dir / "home"
        for d in (self.fix, self.home, self.dir / "bin", self.dir / "coord" / "pane-bin", self.dir / "kit" / "bin", self.dir / "proc"):
            d.mkdir(parents=True)
        # the skill as installed: scripts and views.json, in a folder named status-page (the log folder is named after it)
        self.skill = self.dir / "status-page"
        shutil.copytree(SKILL, self.skill, ignore=shutil.ignore_patterns("page", "__pycache__"))
        self.feed_path = self.skill / "scripts" / "feed.py"
        for path, text in ((self.dir / "coord" / "pane-bin" / "ledger", FAKE_VIEW), (self.dir / "bin" / "other", FAKE_VIEW), (self.dir / "bin" / "gh", FAKE_GH),
                           (self.dir / "kit" / "bin" / "workflows", FAKE_VIEW), (self.dir / "kit" / "bin" / "views.stub", FAKE_COMPOSER)):
            path.write_text(text % {"py": sys.executable})
            path.chmod(0o755)
        self.server = Storage()
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.put("gh.json", {})
        self.view([])
        self.view([], name="workflows")
        self.proc(load=0.5, processes=40)
        (self.dir / "tmpvol").mkdir()
        self.env = {"PATH": f"{self.dir / 'bin'}:{os.environ['PATH']}", "HOME": str(self.home), "XDG_STATE_HOME": str(self.state), "FAKE_FIX": str(self.fix),
                    "COORDINATOR_STATE_DIR": str(self.dir / "coord"), "AGENT_KIT": str(self.dir / "kit"), "STATUS_PAGE_PROC": str(self.dir / "proc"),
                    "STATUS_PAGE_POD": str(self.fix / "pod.json"), "STATUS_PAGE_TMP": str(self.dir / "tmpvol"), "STATUS_PAGE_TMP_LIMIT": "100000",
                    "STATUS_PAGE_BASE": f"http://127.0.0.1:{self.server.server_port}", "STATUS_PAGE_ID": "page1"}

    def put(self, name, value):
        (self.fix / name).write_text(json.dumps(value))

    def view(self, lines, name="ledger", **kw):
        """What a view's command (the ledger, `other` or the kit's `workflows`) answers: these lines in a fresh snapshot, or (None) nothing at all, so the command fails."""
        path = self.fix / f"{name}-view.json"
        if lines is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(json.dumps(snap(lines, view=name, **kw)))

    def add_view(self):
        """A second command view, `other`, read through the same fake program as the ledger, answering what rig.view(..., name="other") says."""
        path = self.skill / "views.json"
        data = json.loads(path.read_text())
        data["views"].insert(1, {"id": "other", "title": "Other", "argv": [str(self.dir / "bin" / "other"), "view", "--json"], "back": "feed --off other"})
        path.write_text(json.dumps(data))
        self.view([], name="other")

    def composer(self, mode="ok"):
        """Install the kit's `views` command (a stand-in for it) with this behaviour, or remove it."""
        target = self.dir / "kit" / "bin" / "views"
        target.unlink(missing_ok=True)
        (self.fix / "composer-mode").write_text(mode or "ok")
        if mode:
            shutil.copy(self.dir / "kit" / "bin" / "views.stub", target)

    def proc(self, load, processes):
        shutil.rmtree(self.dir / "proc")
        (self.dir / "proc").mkdir()
        (self.dir / "proc" / "loadavg").write_text(f"{load} {load} {load} 1/{processes} 4242\n")
        for n in range(1, processes + 1):
            (self.dir / "proc" / str(n)).mkdir()

    def daemon(self, started, pid=13, command="node --experimental-strip-types /home/agent/git/coordinator/src/coordinatord/main.ts", name="node (main)"):
        """The coordinator daemon as the fake /proc shows it: a process `pid` with this command line that started at `started` (a datetime; the fake machine booted at the
        Unix time 1700000000 and counts 100 ticks a second), and the pid file that names it. Call it after `proc`, which empties the fake /proc."""
        folder = self.dir / "proc" / str(pid)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "cmdline").write_bytes(command.replace(" ", "\0").encode())
        ticks = int((started.timestamp() - 1700000000) * 100)
        (folder / "stat").write_text(f"{pid} ({name}) S 1 {pid} {pid} 0 -1 4194560 100 0 0 0 1 1 0 0 20 0 11 0 {ticks} 123456789 5000 18446744073709551615 0 0 0 0 0 0 0 0 0 0 0 0 17 3 0 0 0 0 0\n")
        (self.dir / "proc" / "stat").write_text("cpu  1 2 3 4\nbtime 1700000000\n")
        (self.dir / "coord" / "coordinatord.pid").write_text(f"{pid}\n")

    def pod(self, ready=True, phase="Running", name="host-1", ended=None, last=None, **restarts):
        """What the cluster says about the agent host's pod: container restart counts as keyword arguments (default none), or nothing (the file is removed) when ready is
        None. `last` is how the containers last stopped ({"daemon": ("Error", 75)}); `ended` is a list of other pods of the app that failed, each (name, reason, message, when)."""
        path = self.fix / "pod.json"
        if ready is None:
            path.unlink(missing_ok=True)
            return
        counts = restarts or {"daemon": 0, "t3": 0}
        statuses = []
        for n, c in counts.items():
            status = {"name": n, "restartCount": c, "ready": ready or n != "daemon"}
            if last and n in last:
                status["lastState"] = {"terminated": {"reason": last[n][0], "exitCode": last[n][1]}}
            statuses.append(status)
        pod = {"metadata": {"name": name}, "status": {"phase": phase, "conditions": [{"type": "Ready", "status": "True" if ready else "False"}], "containerStatuses": statuses}}
        gone = [{"metadata": {"name": n}, "status": {"phase": "Failed", "reason": r, "message": m, "conditions": [{"type": "Ready", "status": "False", "lastTransitionTime": w}], "containerStatuses": []}}
                for n, r, m, w in ended or []]
        path.write_text(json.dumps({"pod": pod, "others": gone} if gone else pod))

    def settings(self, **body):
        path = self.dir / "settings.json"
        path.write_text(json.dumps(body))
        self.env["STATUS_PAGE_SETTINGS"] = str(path)

    def feed(self, *args, env=None, timeout=60):
        return subprocess.run([sys.executable, "-I", str(self.feed_path), *args], capture_output=True, text=True, stdin=subprocess.DEVNULL, env={**self.env, **(env or {})}, timeout=timeout)

    def once(self, real=False, env=None, timeout=60):
        """feed.py --once. `real` starts it as a process every time. Otherwise it goes through inproc.run: the first call in a test process is a real start, the rest run its code here, with its ledger and gh calls to the rig's made-up scripts run here too."""
        if real:
            return self.feed("--once", env=env, timeout=timeout)
        with mock.patch.object(subprocess, "run", _fake_run(subprocess.run)):
            return inproc.run(self.feed_path, "--once", env={**self.env, **(env or {})}, command="feed.py")

    @property
    def lines(self):
        return {l["key"]: l for l in json.loads(self.server.data["lines"])["lines"]}

    def page(self, page, key):
        return json.loads(self.server.pages[page][key])

    def log(self):
        p = self.state / "status-page" / "log.jsonl"
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []

    def calls(self, name):
        p = self.fix / name
        return p.read_text().splitlines() if p.exists() else []

    def gh_calls(self):
        return self.calls("gh-calls")

    def close(self):
        self.server.shutdown()
        self.server.server_close()



class FeedTest(unittest.TestCase):
    def setUp(self):
        self.rig = Rig()
        self.addCleanup(self.rig.close)

    def test_exit_codes(self):
        rig = self.rig
        rig.view([ask(1)])
        lock_dir = rig.state / "status-page"
        lock_dir.mkdir(parents=True)
        (lock_dir / "lock").write_text("left by a run that was killed")
        ok = rig.once(real=True)
        self.assertEqual((ok.returncode, rig.server.writes), (0, 2), ok.stderr)
        rig.once(real=True)
        self.assertEqual(rig.server.writes, 4, "a run with nothing changed still writes, so the as-at time moves")
        before = rig.server.writes
        held = open(lock_dir / "lock", "w")
        fcntl.flock(held, fcntl.LOCK_EX)
        r = rig.once(real=True)
        self.assertEqual((r.returncode, rig.server.writes), (3, before))
        held.close()
        missing = rig.once(real=True, env={"STATUS_PAGE_ID": "", "HOME": str(rig.dir)})
        self.assertEqual((missing.returncode, rig.server.writes), (2, before))
        rig.view(None)
        unreadable = rig.once(real=True)
        self.assertEqual((unreadable.returncode, list(rig.lines)), (0, ["view:ledger"]), "a view that cannot be read is a red line, not a failed run")
        rig.view([ask(1)])
        rig.server.down = {"all"}
        self.assertEqual(rig.once(real=True).returncode, 1)
        self.assertEqual([x["outcome"] for x in rig.log()], ["ok", "ok", "skipped", "refused", "ok", "failed"])

    def test_lines_pass_through_in_the_order_of_the_views(self):
        rig = self.rig
        rig.add_view()
        given = [ask(1), ask(3, "waiting"), ask(4, link_url="javascript:alert(1)"), olrow(2, "know"), olrow(1, "done")]
        rig.view(given)
        rig.view([vline("other:a", "running"), vline("other:b")], name="other")
        self.assertEqual(rig.once().returncode, 0)
        self.assertEqual(list(rig.lines), ["ledger:ask:1", "ledger:ask:3", "ledger:ask:4", "ledger:ol:2", "ledger:ol:1", "other:a", "other:b"], "each view's own order, the views in the order of views.json")
        self.assertEqual(rig.lines["ledger:ask:1"], given[0], "a line reaches the page as the view wrote it")
        self.assertEqual(rig.lines["ledger:ask:3"]["kind"], "waiting")
        self.assertNotIn("link_url", rig.lines["ledger:ask:4"], "a link that is not http(s) is dropped")
        self.assertNotIn("link_label", rig.lines["ledger:ask:4"])
        self.assertEqual(rig.lines["ledger:ol:2"]["tag"], "reported")

    def test_a_view_that_cannot_be_read_is_one_red_line(self):
        for composer in (None, "ok"):  # the same answers through the kit's command and through the fallback
            with self.subTest(composer=composer):
                rig = Rig()
                self.addCleanup(rig.close)
                rig.composer(composer)
                rig.add_view()
                rig.view([ask(1), olrow(1)])
                rig.view([vline("other:a")], name="other")
                self.assertEqual(rig.once().returncode, 0)
                self.assertEqual(list(rig.lines), ["ledger:ask:1", "ledger:ol:1", "other:a"])
                rig.view([ask(1)], ok=False, error="database is locked")  # even a view that says not ok but still sends lines: none of them is shown
                self.assertEqual(rig.once().returncode, 0)
                self.assertEqual(list(rig.lines), ["view:ledger", "other:a"], "no ledger line from an earlier read is kept, and the other view is untouched")
                red = rig.lines["view:ledger"]
                self.assertEqual((red["kind"], red["check"], red["title"]), ("need", "failed", "The ledger view cannot be read: database is locked"))
                entries = {v["id"]: v for v in rig.page("page1", "views")["views"]}
                self.assertEqual((entries["ledger"]["ok"], entries["ledger"]["error"], entries["ledger"]["lines"], entries["other"]["ok"]), (False, "database is locked", 0, True))
                rig.view(None)  # the command itself fails
                rig.once()
                self.assertEqual(list(rig.lines), ["view:ledger", "other:a"])
                self.assertIn("exit 1", rig.lines["view:ledger"]["title"])
                rig.view([vline("other:zzz")])  # a line that is not of this view
                rig.once()
                self.assertEqual(list(rig.lines), ["view:ledger", "other:a"])
                self.assertIn("not a line of this view", rig.lines["view:ledger"]["title"])
                rig.view([vline("ledger:x", "shout")])
                rig.once()
                self.assertIn("not a line of this view", rig.lines["view:ledger"]["title"])
                rig.view([ask(1)])  # it reads again: the lines are back and the red line is gone
                rig.once()
                self.assertEqual(list(rig.lines), ["ledger:ask:1", "other:a"])

    def test_a_bad_read_time_is_one_red_line(self):
        for composer in (None, "ok"):
            with self.subTest(composer=composer):
                rig = Rig()
                self.addCleanup(rig.close)
                rig.composer(composer)
                rig.view([ask(1)])
                self.assertEqual((rig.once().returncode, list(rig.lines)), (0, ["ledger:ask:1"]))
                for name, value in (("null", None), ("a number", 1764489600), ("true", True), ("a list", ["x"]), ("not a time", "soon"), ("a day ahead", read_stamp(datetime.timedelta(days=-1)))):
                    with self.subTest(read_at=name):
                        rig.view([ask(1)], read_at=value)
                        self.assertEqual(rig.once().returncode, 0, "one view's bad answer does not fail the run")
                        self.assertEqual(list(rig.lines), ["view:ledger"], "and the last good lines are not kept")
                        self.assertIn("The ledger view cannot be read", rig.lines["view:ledger"]["title"])
                        self.assertIn("error", rig.log()[-1]["views"]["ledger"], "the log says why")
                snapshot = json.loads((rig.fix / "ledger-view.json").read_text())
                del snapshot["read_at"]
                (rig.fix / "ledger-view.json").write_text(json.dumps(snapshot))
                rig.once()
                self.assertEqual(list(rig.lines), ["view:ledger"], "a snapshot with no read time")
                rig.view([ask(1)], read_at=read_stamp(datetime.timedelta(seconds=-30)))
                rig.once()
                self.assertEqual(list(rig.lines), ["ledger:ask:1"], "a read a few seconds ahead is clock skew, not an error")
        with_composer = rig.log()[-1]
        self.assertEqual(with_composer["route"], "composer")
        rig.composer(None)
        rig.once()
        self.assertEqual((rig.log()[-1]["route"], rig.log()[-1]["composer_error"]), ("direct", "the views command is not installed"), "the log says why the kit's command was not used")

    def test_a_stale_view_is_not_shown_as_current(self):
        rig = self.rig
        old = read_stamp(datetime.timedelta(minutes=4))
        rig.view([ask(1)], read_at=old)
        self.assertEqual(rig.once().returncode, 0)
        self.assertEqual(list(rig.lines), ["view:ledger"])
        self.assertIn("older than 3 minutes", rig.lines["view:ledger"]["title"])
        entry = rig.page("page1", "views")["views"][0]
        self.assertEqual((entry["ok"], entry["read_at"], entry["lines"]), (False, old, 0), "the view's own read time is kept, so the page says how old it is")
        rig.view([ask(1)], read_at=read_stamp(datetime.timedelta(minutes=2)))
        rig.once()
        self.assertEqual(list(rig.lines), ["ledger:ask:1"])

    def test_the_kit_command_and_the_fallback(self):
        rig = self.rig
        rig.view([ask(1), olrow(1, "know")])
        self.assertEqual(rig.once().returncode, 0)
        direct = dict(rig.lines)
        self.assertEqual(rig.log()[-1]["route"], "direct", "no views command installed: the feed runs the view's own command")
        rig.composer()
        rig.once()
        self.assertEqual((rig.log()[-1]["route"], rig.lines), ("composer", direct), "the same lines either way")
        sources = json.loads(rig.calls("composer-calls")[-1])
        self.assertEqual(sources, ["--source", f"command:ledger:{rig.dir / 'coord' / 'pane-bin' / 'ledger'}", "view", "--json",
                                   "--source", f"command:workflows:{rig.dir / 'kit' / 'bin' / 'workflows'}", "view", "--json", "--timeout-ms", "8000"], "one --source for each command view, in the order of views.json")
        for mode in ("exit", "junk"):
            rig.composer(mode)
            rig.once()
            self.assertEqual((rig.log()[-1]["route"], rig.lines), ("direct", direct), f"a views command that {mode}s is not the end of the page")
        rig.composer(None)
        rig.settings(programs={"views": str(rig.dir / "kit" / "bin" / "views.stub")})
        rig.once()
        self.assertEqual(rig.log()[-1]["route"], "composer", "the path of the views command is a setting")
        rig.settings(programs={"ledger": [str(rig.dir / "bin" / "other"), "view", "--json"]})
        (rig.fix / "other-view.json").write_text(json.dumps(snap([vline("ledger:o")])))
        rig.once()
        self.assertEqual(list(rig.lines), ["ledger:o"], "so is the command of a view")

    def test_views_are_read_at_once(self):
        rig = self.rig
        rig.add_view()
        for name in ("ledger", "other"):
            rig.view([vline(f"{name}:a")], name=name)
            (rig.fix / f"{name}-view.json.sleep").write_text("3")
        began = time.monotonic()
        self.assertEqual(rig.once().returncode, 0)
        self.assertLess(time.monotonic() - began, 5.5, "two views that take 3 s each take about 3 s together, not 6 s one after the other (the margin is for a slow, busy host)")
        self.assertEqual(list(rig.lines), ["ledger:a", "other:a"])

    def test_pending_views_are_skipped_and_a_view_can_be_switched_off(self):
        rig = self.rig
        rig.view([ask(1)])
        rig.once()
        log = rig.log()[-1]
        self.assertEqual(log["views_pending"], ["board"], "said in the log, not on the page")
        self.assertEqual([v["id"] for v in rig.page("page1", "views")["views"]], ["ledger", "workflows", "host"])
        self.assertEqual(rig.feed("--off", "ledger").returncode, 0)
        rig.once()
        self.assertEqual((list(rig.lines), rig.log()[-1]["views_off"], [v["id"] for v in rig.page("page1", "views")["views"]]), ([], ["ledger"], ["workflows", "host"]))
        self.assertEqual(len(rig.calls("calls-ledger")), 1, "a view that is off is not read")
        self.assertEqual(rig.feed("--off", "nosuch").returncode, 2)
        self.assertEqual(rig.feed("--on", "ledger").returncode, 0)
        rig.once()
        self.assertEqual((list(rig.lines), rig.log()[-1]["views_off"]), (["ledger:ask:1"], []))

    def test_the_workflows_view_is_the_kits_command(self):
        rig = self.rig
        given = [vline("workflows:run-a", "running", ws="change", title="Run run-a of change is at Implement"), vline("workflows:run-b", "done", ws="change", title="Run run-b of change finished")]
        rig.view(given, name="workflows")
        rig.view([ask(1)])
        self.assertEqual(rig.once().returncode, 0)
        self.assertEqual(list(rig.lines), ["ledger:ask:1", "workflows:run-a", "workflows:run-b"], "its lines are `workflows:<run id>`, after the ledger's, as views.json orders them")
        self.assertEqual((rig.lines["workflows:run-a"], rig.lines["workflows:run-b"]), (given[0], given[1]), "a line reaches the page as the kit wrote it")
        self.assertEqual(rig.calls("calls-workflows"), ["view --json"], "read through the kit's command with exactly these words")
        entry = next(v for v in rig.page("page1", "views")["views"] if v["id"] == "workflows")
        self.assertEqual((entry["title"], entry["ok"], entry["lines"]), ("Workflows", True, 2))
        self.assertRegex(entry["back"], r"feed\.py --off workflows$")
        # a command that fails, or one that is not installed, is one red line and the ledger is untouched
        for how in ("fails", "is missing"):
            with self.subTest(how):
                if how == "fails":
                    rig.view(None, name="workflows")
                else:
                    (rig.dir / "kit" / "bin" / "workflows").unlink()
                self.assertEqual(rig.once().returncode, 0)
                self.assertEqual(list(rig.lines), ["ledger:ask:1", "view:workflows"], "no workflows line from the earlier read is kept")
                red = rig.lines["view:workflows"]
                self.assertEqual((red["kind"], red["check"], red["title"].startswith("The workflows view cannot be read: ")), ("need", "failed", True))
                self.assertEqual(rig.log()[-1]["views"]["workflows"]["ok"], False)
        # the way back
        rig.view(given, name="workflows")
        shutil.copy(rig.dir / "bin" / "other", rig.dir / "kit" / "bin" / "workflows")
        rig.once()
        self.assertEqual(list(rig.lines), ["ledger:ask:1", "workflows:run-a", "workflows:run-b"])
        reads = len(rig.calls("calls-workflows"))
        self.assertEqual(rig.feed("--off", "workflows").returncode, 0)
        rig.once()
        self.assertEqual((list(rig.lines), rig.log()[-1]["views_off"], len(rig.calls("calls-workflows"))), (["ledger:ask:1"], ["workflows"], reads), "a view that is off is not read")

    def test_the_views_key_and_each_views_own_page(self):
        rig = self.rig
        rig.add_view()
        rig.settings(views={"ledger": "pageL", "other": "pageO"})
        rig.view([ask(1), olrow(1)])
        rig.view([vline("other:a")], name="other")
        self.assertEqual(rig.once().returncode, 0)
        main = rig.page("page1", "views")
        base = f"http://127.0.0.1:{rig.server.server_port}"
        self.assertEqual((main["v"], [v["id"] for v in main["views"]]), (1, ["ledger", "other", "workflows", "host"]))
        ledger = main["views"][0]
        self.assertEqual({k: ledger[k] for k in ("title", "ok", "lines", "address", "back")},
                         {"title": "Ledger", "ok": True, "lines": 2, "address": f"{base}/a/pageL", "back": ledger["back"]})
        self.assertRegex(ledger["back"], r"feed\.py --off ledger$")
        self.assertIsNone(main["views"][3]["address"])
        self.assertRegex(ledger["read_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(list(rig.lines), ["ledger:ask:1", "ledger:ol:1", "other:a"])
        for page, keys, entry in (("pageL", ["ledger:ask:1", "ledger:ol:1"], main["views"][0]), ("pageO", ["other:a"], main["views"][1])):
            own = rig.page(page, "lines")
            self.assertEqual(([l["key"] for l in own["lines"]], own["as_at"]), (keys, rig.page("page1", "lines")["as_at"]))
            self.assertEqual(rig.page(page, "views")["views"], [entry], "its own page holds only its own entry")
        self.assertEqual(sorted(rig.server.pages["pageL"]), ["lines", "views"], "a view page is written two keys and nothing else, so it has no marks and no actions")
        # one view page that cannot be written does not stop the others or the main page
        rig.server.down = {"pageO"}
        before = rig.page("page1", "lines")["as_at"]
        time.sleep(1.1)
        self.assertEqual(rig.once().returncode, 0)
        self.assertEqual(rig.log()[-1]["view_pages_failed"], ["other"])
        self.assertNotEqual(rig.page("page1", "lines")["as_at"], before)
        self.assertEqual(rig.page("pageL", "lines")["as_at"], rig.page("page1", "lines")["as_at"])
        # an unreadable view: its own page shows the one red line
        rig.server.down = set()
        rig.view(None)
        rig.once()
        self.assertEqual([l["key"] for l in rig.page("pageL", "lines")["lines"]], ["view:ledger"])
        self.assertFalse(rig.page("pageL", "views")["views"][0]["ok"])

    def test_host_load(self):
        rig = self.rig
        self.assertEqual(rig.once().returncode, 0)
        host = rig.log()[-1]["host"]
        self.assertEqual((host["load1"], host["processes"]), (0.5, 40), "the numbers are in the log every run")
        self.assertNotIn("host:load", rig.lines)
        cpus = host["cpus"]
        rig.proc(load=8 * cpus, processes=40)
        rig.once()
        self.assertNotIn("host:load", rig.lines, "eight times the CPUs is the limit, not over it")
        rig.proc(load=8 * cpus + 1, processes=40)
        rig.once()
        line = rig.lines["host:load"]
        self.assertEqual((line["kind"], line["check"], line["title"]), ("need", "failed", f"The agent host is overloaded: load {8 * cpus + 1} on {cpus} CPUs, 40 processes"))
        self.assertEqual([k for k in rig.lines if k.startswith("host:")], ["host:load"], "one line")
        rig.proc(load=0.5, processes=5000)
        rig.once()
        self.assertNotIn("host:load", rig.lines)
        rig.proc(load=0.5, processes=5001)
        rig.once()
        self.assertIn("0.5 on", rig.lines["host:load"]["title"])
        self.assertTrue(rig.lines["host:load"]["title"].endswith("5001 processes"))
        shutil.rmtree(rig.dir / "proc")
        self.assertEqual(rig.once().returncode, 0)
        self.assertIn("The host view cannot be read", rig.lines["view:host"]["title"])

    def test_host_pod(self):
        rig = self.rig
        host_keys = lambda: sorted(k for k in rig.lines if k.startswith("host:"))  # noqa: E731
        rig.once()
        self.assertEqual((host_keys(), rig.log()[-1]["host"]["pod_error"]), ([], "FileNotFoundError"), "no answer from the cluster: no pod lines, and the log says why")
        rig.pod(daemon=13, t3=0)
        rig.once()
        self.assertEqual((host_keys(), rig.log()[-1]["host"]["pod"]), ([], {"ready": True, "phase": "Running", "restarts": {"daemon": 13, "t3": 0}}),
                         "the first sight of a pod sets the baseline: old restarts are not news")
        rig.pod(daemon=13, t3=0)
        rig.once()
        self.assertEqual(host_keys(), [])
        rig.pod(daemon=14, t3=0)
        rig.once()
        line = rig.lines["host:restarts"]
        self.assertEqual((host_keys(), line["kind"], line["check"], line["title"]), (["host:restarts"], "need", "failed", "The agent host restarted daemon (restart 14 in all)"))
        rig.once()
        self.assertIn("host:restarts", rig.lines, "it stays while the rise is less than an hour old")
        memory = rig.state / "status-page" / "host-restarts.json"
        data = json.loads(memory.read_text())
        data["containers"]["daemon"]["rose_at"] = "2020-01-01T00:00:00Z"
        memory.write_text(json.dumps(data))
        rig.once()
        self.assertEqual(host_keys(), [], "an hour later it is gone")
        rig.pod(ready=False, daemon=14, t3=0)
        rig.once()
        line = rig.lines["host:pod"]
        self.assertEqual((host_keys(), line["kind"], line["check"], line["title"]), (["host:pod"], "need", "failed", "The agent host pod is not ready: daemon not ready"))
        rig.pod(phase="Pending", daemon=14, t3=0)
        rig.once()
        self.assertEqual((host_keys(), rig.lines["host:pod"]["title"]), (["host:pod"], "The agent host pod is not ready: Pending"))
        rig.pod(daemon=14, t3=0)
        rig.once()
        self.assertEqual(host_keys(), [], "ready again: the line goes")
        rig.pod(name="host-2", daemon=0, t3=0)
        rig.once()
        self.assertEqual(host_keys(), [], "a replaced pod starts a new baseline, and a count that fell is not a rise")
        rig.pod(ready=None)
        rig.once()
        self.assertEqual(host_keys(), [])
        rig.pod(daemon=1, t3=0)
        rig.once()
        self.assertEqual(host_keys(), [], "a pod that could not be read leaves the memory alone")
        rig.pod(daemon=2, t3=0)
        rig.once()
        self.assertEqual(host_keys(), ["host:restarts"])
        rig.add_view()
        rig.once()
        self.assertEqual([k for k in rig.lines if k.startswith("host:")], ["host:restarts"], "one line for the restarts however many views")

    def test_the_daemon_restart_needs_no_credential(self):
        """The daemon's feed runs in a container with no cluster token: a restart shows from the daemon's own process start, kept in host-restarts.json."""
        rig = self.rig
        first = datetime.datetime(2026, 11, 30, 10, 0, 0, tzinfo=datetime.timezone.utc)
        keys = lambda: sorted(k for k in rig.lines if k.startswith("host:"))  # noqa: E731
        memory = rig.state / "status-page" / "host-restarts.json"
        rig.daemon(first)
        rig.once()
        self.assertEqual((keys(), rig.log()[-1]["host"]["daemon_started"]), ([], "2026-11-30T10:00:00Z"), "the first sight only sets the baseline")
        self.assertEqual(json.loads(memory.read_text())["daemon"]["started"], "2026-11-30T10:00:00Z")
        rig.once()
        self.assertEqual(keys(), [], "the same start is no news")
        rig.daemon(first + datetime.timedelta(seconds=4))
        rig.once()
        self.assertEqual(keys(), [], "a start a few seconds off is the same process (the boot time moves a little)")
        later = first + datetime.timedelta(minutes=95)
        rig.daemon(later)
        rig.once()
        line = rig.lines["host:restarts"]
        self.assertEqual((keys(), line["kind"], line["check"], line["title"], line["ws"]), (["host:restarts"], "need", "failed", "The Coordinator daemon restarted at 11:35Z", "Agent host"))
        self.assertIn("2026-11-30T10:00:00Z", line["detail"])
        rig.once()
        self.assertIn("host:restarts", rig.lines, "it stays while the change is less than an hour old")
        data = json.loads(memory.read_text())
        data["daemon"]["changed_at"] = "2020-01-01T00:00:00Z"
        memory.write_text(json.dumps(data))
        rig.once()
        self.assertEqual(keys(), [], "an hour later it is gone, and the same start brings it back no more")
        rig.once()
        self.assertEqual(keys(), [])
        # a pid from a sibling container names some other process in this one's list: not the daemon, so no start and no change to the memory
        rig.proc(load=0.5, processes=40)
        rig.daemon(later + datetime.timedelta(hours=3), command="t3 serve --host 0.0.0.0")
        before = memory.read_text()
        rig.once()
        self.assertEqual((keys(), rig.log()[-1]["host"]["daemon_started"], memory.read_text()), ([], None, before))
        # a name with spaces and brackets does not move the start's field
        self.assertEqual(views_module.read_daemon_start(str(rig.dir / "coord"), str(rig.dir / "proc")), None)
        rig.daemon(later, name="node (a) b")
        self.assertEqual(views_module.read_daemon_start(str(rig.dir / "coord"), str(rig.dir / "proc"), ticks=100), later)
        self.assertIsNone(views_module.read_daemon_start(str(rig.dir / "nowhere"), str(rig.dir / "proc")))

    def test_the_daemon_restart_and_the_pod_read_in_one_run(self):
        """Where a process can read both (a container with the token that also sees the daemon), the two restart memories live in one file and one line is shown."""
        rig = self.rig
        first = datetime.datetime(2026, 11, 30, 10, 0, 0, tzinfo=datetime.timezone.utc)
        memory = rig.state / "status-page" / "host-restarts.json"
        rig.daemon(first)
        rig.pod(daemon=1, t3=0)
        rig.once()
        data = json.loads(memory.read_text())
        self.assertEqual((data["daemon"]["started"], data["pod"], data["containers"]["daemon"]["count"]), ("2026-11-30T10:00:00Z", "host-1", 1), "the first run keeps both baselines")
        rig.daemon(first + datetime.timedelta(hours=2))
        rig.pod(daemon=2, t3=0)
        rig.once()
        host = sorted(k for k in rig.lines if k.startswith("host:"))
        self.assertEqual((host, rig.lines["host:restarts"]["title"]), (["host:restarts"], "The agent host restarted daemon (restart 2 in all)"), "one restart line, the pod's")
        data = json.loads(memory.read_text())
        self.assertEqual((data["daemon"]["started"], data["daemon"]["was"], data["containers"]["daemon"]["count"]), ("2026-11-30T12:00:00Z", "2026-11-30T10:00:00Z", 2), "both memories moved on")

    def test_the_pod_error_says_what_is_missing(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        account = Path(tempfile.mkdtemp(dir=SCRATCH))
        full = {"KUBERNETES_SERVICE_HOST": "10.0.0.1", "KUBERNETES_SERVICE_PORT": "443", "HOSTNAME": "p"}
        self.assertEqual(views_module.pod_missing(str(account), {}), "no cluster address, no token, no HOSTNAME")
        self.assertEqual(views_module.pod_missing(str(account), full), "no token")
        self.assertEqual(views_module.pod_missing(str(account), {**full, "KUBERNETES_SERVICE_PORT": ""}), "no cluster address, no token")
        (account / "token").write_text("t")
        self.assertEqual(views_module.pod_missing(str(account), full), "")
        self.assertEqual(views_module.pod_missing(str(account), {k: v for k, v in full.items() if k != "HOSTNAME"}), "no HOSTNAME")
        reason = lambda env: views_module.host_snapshot({"id": "host"}, now, lambda: {"load1": 0, "cpus": 4, "processes": 1}, lambda: None, None, None, 0, None,  # noqa: E731
                                                       lambda: views_module.pod_missing(str(account / "x"), env))[1]["pod_error"]
        self.assertEqual(reason(full), "not a pod (no token)")

    def test_host_pod_reasons(self):
        rig = self.rig
        rig.pod(daemon=0, t3=0)
        rig.once()
        rig.pod(daemon=1, t3=0, last={"daemon": ("Error", 75)})
        rig.once()
        line = rig.lines["host:restarts"]
        self.assertEqual((line["title"], line["detail"]), ("The agent host restarted daemon (restart 1 in all)", "daemon last stopped: Error, exit 75."))
        rig.pod(name="host-2", daemon=0, t3=0, ended=[("host-1", "Evicted", 'Usage of EmptyDir volume "tmp"  exceeds the limit "16Gi".', iso(NOW - datetime.timedelta(minutes=5)))])
        rig.once()
        line = rig.lines["host:restarts"]
        self.assertEqual(line["title"], "The agent host pod was evicted and replaced")
        self.assertIn('Pod host-1 ended at ', line["detail"])
        self.assertIn('Evicted. Usage of EmptyDir volume "tmp" exceeds the limit "16Gi".', line["detail"], "the cluster's own words, spaces folded")
        self.assertEqual(rig.log()[-1]["host"]["pod"]["ended"], ["host-1"])
        rig.pod(name="host-2", daemon=0, t3=0, ended=[("host-1", "Evicted", "old", iso(NOW - datetime.timedelta(hours=2)))])
        rig.once()
        self.assertNotIn("host:restarts", rig.lines, "an eviction older than an hour is not news")
        rig.pod(name="host-2", daemon=0, t3=0, ended=[("host-1", "Evicted", "old", "not a time")])
        self.assertEqual(rig.once().returncode, 0)
        self.assertNotIn("host:restarts", rig.lines)

    def test_host_tmp(self):
        rig = self.rig
        rig.once()
        host = rig.log()[-1]["host"]
        self.assertEqual((host["tmp_bytes"], host["tmp_whole"], "host:tmp" in rig.lines), (0, True, False), "the number is in the log every run")
        (rig.dir / "tmpvol" / "a" / "b").mkdir(parents=True)
        (rig.dir / "tmpvol" / "a" / "b" / "big").write_bytes(b"x" * 90000)
        rig.once()
        self.assertNotIn("host:tmp", rig.lines, "under the limit")
        self.assertGreater(rig.log()[-1]["host"]["tmp_bytes"], 0)
        (rig.dir / "tmpvol" / "more").write_bytes(b"x" * 200000)
        rig.once()
        line = rig.lines["host:tmp"]
        self.assertEqual((line["kind"], line["check"]), ("need", "failed"))
        self.assertTrue(line["title"].startswith("The agent host's /tmp is filling up: 0.0 GiB of its 16 GiB limit"))
        self.assertEqual([k for k in rig.lines if k.startswith("host:")], ["host:tmp"], "one line")
        shutil.rmtree(rig.dir / "tmpvol")
        self.assertEqual(rig.once().returncode, 0, "no /tmp to read: no line, no failure")
        self.assertEqual(rig.log()[-1]["host"]["tmp_whole"], False)

    def test_soft_failures(self):
        rig = self.rig
        rig.pod(daemon=0, t3=0)
        rig.once()
        memory = rig.state / "status-page" / "host-restarts.json"
        data = json.loads(memory.read_text())
        data["containers"]["daemon"]["rose_at"] = 12345  # a damaged memory file: not a time
        memory.write_text(json.dumps(data))
        rig.pod(daemon=0, t3=0)
        self.assertEqual(rig.once().returncode, 0)
        self.assertEqual(json.loads(memory.read_text())["containers"]["daemon"]["rose_at"], None)
        memory.write_text("[1, 2")  # not JSON
        self.assertEqual(rig.once().returncode, 0)
        memory.write_text("[]")
        self.assertEqual(rig.once().returncode, 0)
        # a cut or odd answer from the cluster is no pod lines and a reason in the log, not a failed run
        now = datetime.datetime.now(datetime.timezone.utc)
        for error in (http.client.IncompleteRead(b""), http.client.BadStatusLine("x"), OSError("down"), ValueError("junk")):
            with self.subTest(error=type(error).__name__):
                snapshot, numbers = views_module.host_snapshot({"id": "host"}, now, lambda: {"load1": 0, "cpus": 4, "processes": 1}, lambda: (_ for _ in ()).throw(error))
                self.assertEqual((snapshot["ok"], snapshot["lines"], numbers["pod_error"]), (True, [], type(error).__name__))
        snapshot, numbers = views_module.host_snapshot({"id": "host"}, now, lambda: {"load1": 0, "cpus": 4, "processes": 1}, lambda: None)
        self.assertEqual(numbers["pod_error"], "not a pod", "with nothing said about what is missing, the reason is only that")
        # --off with a state folder it cannot write: logged, exit 1, no traceback
        (rig.state / "status-page" / "views-off.json").mkdir()
        done = rig.feed("--off", "ledger")
        self.assertEqual((done.returncode, "Traceback" in done.stderr, rig.log()[-1]["outcome"], rig.log()[-1]["reason"]), (1, False, "failed", "views-off.json is not writable"))

    def test_github_reads(self):
        rig = self.rig
        rig.put("gh.json", {f"pr view {n}": "MERGED" for n in range(1, 26)})
        rig.view([olrow(n, "done", ref=pr(n)) for n in range(1, 26)])
        self.assertEqual(rig.once().returncode, 0)
        self.assertEqual(len(rig.gh_calls()), 20)
        self.assertEqual(rig.log()[-1]["gh_calls"], 20)
        rig.once()
        self.assertEqual(len(rig.gh_calls()), 25)
        rig.once()
        self.assertEqual(len(rig.gh_calls()), 25, "a merged pull request is never read again")
        self.assertEqual(rig.lines["ledger:ol:3"]["tag"], "seen")
        self.assertRegex(rig.lines["ledger:ol:3"]["source"], r"GitHub, pr o/r#3 merged, read \d\d:\d\d UTC")
        # an open one is read again only after five minutes
        rig2 = Rig()
        self.addCleanup(rig2.close)
        rig2.put("gh.json", {"pr view 1": "OPEN"})
        rig2.view([olrow(1, "waiting", ref=pr(1))])
        rig2.once()
        rig2.once()
        self.assertEqual(len(rig2.gh_calls()), 1)
        self.assertNotIn("could not be read", rig2.lines["ledger:ol:1"]["source"], "a good read is not reported as a failed one")
        reads = rig2.state / "status-page" / "gh-reads.json"
        data = json.loads(reads.read_text())
        data["pr:o/r#1"]["tried_at"] -= 290
        reads.write_text(json.dumps(data))
        rig2.once()
        self.assertEqual(len(rig2.gh_calls()), 1, "not yet five minutes")
        data["pr:o/r#1"]["tried_at"] -= 11
        reads.write_text(json.dumps(data))
        rig2.put("gh.json", {"pr view 1": "BROKEN"})
        rig2.once()
        self.assertEqual(len(rig2.gh_calls()), 2)
        line = rig2.lines["ledger:ol:1"]
        self.assertEqual(line["tag"], "seen")
        self.assertIn("could not be read at", line["source"])
        self.assertEqual(rig2.log()[-1]["gh_unreadable"], 1)
        # a running line and its later done line name one pull request: one read for both
        rig3 = Rig()
        self.addCleanup(rig3.close)
        rig3.put("gh.json", {"pr view 5": "OPEN"})
        rig3.view([olrow(1, "running", ref=pr(5)), olrow(2, "done", ref=pr(5))])
        rig3.once()
        self.assertEqual(len(rig3.gh_calls()), 1)
        self.assertEqual(rig3.log()[-1]["gh_calls"], 1)
        # a done line that appears after the cached read of an open pull request is judged on a fresh read, not shown as "Check failed"
        rig4 = Rig()
        self.addCleanup(rig4.close)
        rig4.put("gh.json", {"pr view 7": "OPEN"})
        rig4.view([olrow(1, "running", ref=pr(7))])
        rig4.once()
        rig4.put("gh.json", {"pr view 7": "MERGED"})
        rig4.view([olrow(1, "running", ref=pr(7)), olrow(2, "done", ref=pr(7))])
        rig4.once()
        self.assertEqual(len(rig4.gh_calls()), 2)
        self.assertNotIn("check", rig4.lines["ledger:ol:2"])
        self.assertIn("merged", rig4.lines["ledger:ol:2"]["source"])
        rig4.once()
        self.assertEqual(len(rig4.gh_calls()), 2, "and it is not re-read again until the five minutes are up")
        # never read and unreadable: reported only, with the view's own revision
        rig2.view([olrow(2, "done", ref=pr(2))])
        rig2.once()
        self.assertEqual((rig2.lines["ledger:ol:2"]["tag"], "check" in rig2.lines["ledger:ol:2"], rig2.lines["ledger:ol:2"]["rev"]), ("reported", False, "rev-ledger:ol:2"))
        self.assertIn("could not be read; the lead's report only", rig2.lines["ledger:ol:2"]["source"])

    def test_only_a_link_that_names_a_pull_request_is_read(self):
        rig = self.rig
        rig.put("gh.json", {"pr view 99": "OPEN", "pr view 5": "OPEN"})
        evidence = ask(9, link_url="https://github.com/o/r/pull/99")
        wrong_label = vline("ledger:x", "done", link_label="Open it", link_url="https://github.com/o/r/pull/99")
        rig.view([evidence, wrong_label, olrow(5, "done", ref=pr(5))])
        rig.once()
        self.assertEqual(rig.gh_calls(), ["pr view 5 --repo o/r --json state"], "an ask's evidence link, even to a pull request, is only a link")
        self.assertEqual((rig.lines["ledger:ask:9"], rig.lines["ledger:x"]), (evidence, wrong_label), "and the line is left as the view wrote it")

    def test_check_failed_table(self):
        rig = self.rig
        cases = [("done", pr(1), "OPEN", True), ("done", pr(1), "CLOSED", True), ("done", pr(1), "MERGED", False), ("waiting", pr(1), "OPEN", False),
                 ("done", {"type": "issue", "value": "o/r#2"}, "OPEN", True), ("done", {"type": "issue", "value": "o/r#2"}, "CLOSED", False),
                 ("done", {"type": "tag", "value": "o/r@v1"}, None, True), ("done", {"type": "tag", "value": "o/r@v1"}, "EXISTS", False)]
        for i, (kind, ref, state, failed) in enumerate(cases, 1):
            with self.subTest(kind=kind, ref=ref, state=state):
                key = "repos/o/r/git/ref/tags/v1" if ref["type"] == "tag" else f"{'pr' if ref['type'] == 'pr' else 'issue'} view {ref['value'].split('#')[1]}"
                rig.put("gh.json", {key: state} if state else {})
                shutil.rmtree(rig.state, ignore_errors=True)
                rig.view([olrow(i, kind, ref=ref)])
                self.assertEqual(rig.once().returncode, 0)
                self.assertEqual(rig.lines[f"ledger:ol:{i}"].get("check") == "failed", failed)
        # a check the view made itself is passed through
        rig.view([olrow(30, "done", ref=None), {**olrow(31, "done", ref=None), "check": "failed"}])
        rig.once()
        self.assertEqual({k: rig.lines[k].get("check") for k in ("ledger:ol:30", "ledger:ol:31")}, {"ledger:ol:30": None, "ledger:ol:31": "failed"})

    def test_one_call_to_the_view_a_run_however_many_lines(self):
        rig = self.rig
        rig.view([olrow(i, "done", ref={"type": "ask", "value": str(i)}) for i in range(1, 41)])
        for _ in range(3):
            self.assertEqual(rig.once().returncode, 0)
        self.assertEqual(rig.calls("calls-ledger"), ["view --json"] * 3, "the feed asks the ledger one question and keeps no copy of its rules")
        self.assertEqual(len(rig.lines), 40)

    def test_page_actions_reach_the_log(self):
        rig = self.rig
        rig.view([ask(1)])
        put = lambda k, v: rig.server.data.__setitem__(k, v if isinstance(v, str) else json.dumps(v))  # noqa: E731
        put("a:1000-aaa", {"a": "seen", "n": 3, "at": 1764000000000})
        put("a:2000-bbb", {"a": "save_failed", "n": 1, "at": 1764000001000})
        put("a:3000-ccc", "not json")
        put("a:4000-ddd", {"a": "rm -rf", "n": 1, "at": 1})
        put("a:5000-eee", {"a": "copy", "n": 2, "at": 1764000002000})
        put("a:6000-fff", {"a": "copy_failed", "n": 1, "at": 1764000003000})
        put("m:ledger:ask:1", {"r": "x", "n": 1})
        self.assertEqual(rig.once().returncode, 0)
        page = [r for r in rig.log() if r["script"] == "page"]
        self.assertEqual([(r["action"], r["outcome"], r["count"]) for r in page], [("seen", "ok", 3), ("save_failed", "failed", 1), ("unreadable", "failed", 1), ("unreadable", "failed", 1), ("copy", "ok", 2), ("copy_failed", "failed", 1)])
        self.assertEqual(page[0]["at"], "2025-11-24T16:00:00Z")
        self.assertEqual(rig.log()[-1]["page_actions"], 6)
        self.assertEqual([k for k in rig.server.data if k.startswith("a:")], [], "each record is removed once it is logged")
        self.assertIn("m:ledger:ask:1", rig.server.data, "marks are left alone")
        self.assertEqual(rig.once().returncode, 0)
        self.assertEqual(len([r for r in rig.log() if r["script"] == "page"]), 6)

    def test_revisions(self):
        rig = self.rig
        rig.view([ask(1), olrow(1, "done", ref=pr(1))])
        rig.put("gh.json", {"pr view 1": "OPEN"})
        rig.once()
        first = dict(rig.lines)
        self.assertEqual(first["ledger:ask:1"]["rev"], "rev-ledger:ask:1", "a line the feed adds nothing to keeps the view's revision")
        self.assertNotEqual(first["ledger:ol:1"]["rev"], "rev-ledger:ol:1", "the state read from GitHub is part of the revision")
        rig.once()
        self.assertEqual({k: v["rev"] for k, v in rig.lines.items()}, {k: v["rev"] for k, v in first.items()}, "only the time of a run changed")
        # a brief GitHub failure keeps the last known state, so the line's rev does not flip
        reads = rig.state / "status-page" / "gh-reads.json"
        data = json.loads(reads.read_text())
        data["pr:o/r#1"]["tried_at"] -= 301
        reads.write_text(json.dumps(data))
        rig.put("gh.json", {"pr view 1": "BROKEN"})
        rig.once()
        self.assertEqual(rig.log()[-1]["gh_unreadable"], 1)
        self.assertEqual(rig.lines["ledger:ol:1"]["rev"], first["ledger:ol:1"]["rev"])
        data = json.loads(reads.read_text())
        data["pr:o/r#1"]["tried_at"] -= 301
        reads.write_text(json.dumps(data))
        rig.put("gh.json", {"pr view 1": "MERGED"})
        rig.once()
        self.assertNotEqual(rig.lines["ledger:ol:1"]["rev"], first["ledger:ol:1"]["rev"])
        # the view changed the line: the revision moves with it
        before = rig.lines["ledger:ask:1"]["rev"]
        rig.view([{**ask(1), "rev": "changed"}])
        rig.once()
        self.assertNotEqual(rig.lines["ledger:ask:1"]["rev"], before)

    def test_log_line(self):
        rig = self.rig
        rig.view([ask(1), ask(2), olrow(1, "done", ref=pr(1)), olrow(2, "know")])
        rig.put("gh.json", {"pr view 1": "OPEN"})
        rig.server.data["m:ledger:ask:9"] = "x"
        rig.once()
        line = rig.log()[-1]
        self.assertEqual({k: line[k] for k in ("script", "action", "outcome", "exit", "lines", "by_kind", "by_tag", "check_failed", "gh_calls", "marked", "route", "views", "views_pending", "views_off")},
                         {"script": "feed.py", "action": "once", "outcome": "ok", "exit": 0, "lines": 4, "by_kind": {"done": 1, "know": 1, "need": 2},
                          "by_tag": {"reported": 1, "seen": 3}, "check_failed": 1, "gh_calls": 1, "marked": 1, "route": "direct",
                          "views": {"host": {"ok": True, "lines": 0}, "ledger": {"ok": True, "lines": 4}, "workflows": {"ok": True, "lines": 0}}, "views_pending": ["board"], "views_off": []})
        self.assertIsInstance(line["duration_s"], float)

    def test_views_json_is_the_shape_the_page_and_the_feed_share(self):
        entries = views_module.load_views(SKILL / "views.json")
        self.assertEqual([e["id"] for e in entries], ["ledger", "workflows", "board", "host"])
        self.assertEqual({e["id"] for e in entries if e.get("pending")}, {"board"}, "a view whose command does not exist yet is marked pending")
        self.assertEqual(next(e for e in entries if e["id"] == "workflows")["argv"], ["$AGENT_KIT/bin/workflows", "view", "--json"], "the workflows view is the kit's own command")
        self.assertTrue(next(e for e in entries if e["id"] == "host")["builtin"])
        for e in entries:
            self.assertRegex(e["back"], rf"feed\.py --off {e['id']}$")
        with self.assertRaises(ValueError):
            views_module.load_views(SKILL / "scripts" / "feed.py")

    def test_the_views_module(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        entry = {"id": "v", "title": "V", "argv": ["x"]}
        good = {"view": "v", "title": "V", "read_at": read_stamp(), "ok": True, "lines": [vline("v:1")]}
        self.assertTrue(views_module.check_snapshot(entry, good, now)["ok"])
        for name, bad in (("not an object", []), ("another view", {**good, "view": "w"}), ("no lines", {**good, "lines": None}), ("no time", {**good, "read_at": "soon"}),
                          ("a time without a zone", {**good, "read_at": "2026-11-30T07:00:00"}), ("a line with no title", {**good, "lines": [{**vline("v:1"), "title": None}]}),
                          ("a line of another view", {**good, "lines": [vline("w:1")]})):
            with self.subTest(name):
                self.assertFalse(views_module.check_snapshot(entry, bad, now)["ok"])
        self.assertEqual(views_module.check_snapshot(entry, {**good, "ok": False, "error": "no"}, now)["error"], "no")
        # a view that is too slow times out alone; the fast one is not held up
        fast = {"id": "f", "argv": [sys.executable, "-c", "import json,datetime; print(json.dumps({'view': 'f', 'title': 'F', 'ok': True, 'lines': [], 'read_at': datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}))"]}
        slow = {"id": "s", "argv": [sys.executable, "-c", "import time; time.sleep(30)"]}
        began = time.monotonic()
        with mock.patch.object(views_module, "VIEW_SECONDS", 1):
            read, route, why = views_module.read_views([slow, fast], None, dict(os.environ), now)
        self.assertLess(time.monotonic() - began, 5)
        self.assertEqual((route, [(s["view"], s["ok"]) for s in read], read[0]["error"]), ("direct", [("s", False), ("f", True)], "timed out after 1 s"))
        with self.assertRaises(ValueError):
            views_module.expand("$NO_SUCH_THING/x", {})
        # the host: only over the limit is a line
        cpus = 4
        over = lambda load, procs: views_module.host_snapshot({"id": "host"}, now, lambda: {"load1": load, "cpus": cpus, "processes": procs})[0]["lines"]  # noqa: E731
        self.assertEqual((len(over(32, 5000)), len(over(32.1, 5000)), len(over(0, 5001))), (0, 1, 1))
        self.assertFalse(views_module.host_snapshot({"id": "host"}, now, lambda: (_ for _ in ()).throw(OSError("no /proc")))[0]["ok"])
        # the pod: not a pod is no answer; a pod answer that is not a pod is an error, and the host view still answers
        self.assertIsNone(views_module.read_pod(account="/nonexistent", env={}))
        junk = Path(tempfile.mkdtemp(dir=SCRATCH)) / "junk.json"
        junk.write_text('{"status": {}}')
        with self.assertRaises(ValueError):
            views_module.read_pod(override=str(junk))
        snapshot, numbers = views_module.host_snapshot({"id": "host"}, now, lambda: {"load1": 0, "cpus": cpus, "processes": 1}, lambda: views_module.read_pod(override=str(junk)))
        self.assertEqual((snapshot["ok"], snapshot["lines"], numbers["pod_error"]), (True, [], "ValueError"))
        # /tmp: the tree is walked (the file system's own numbers are the node's), stops over the limit, stops at its time, stays out of links
        tree = Path(tempfile.mkdtemp(dir=SCRATCH))
        (tree / "d").mkdir()
        (tree / "d" / "f").write_bytes(b"x" * 50000)
        (tree / "link").symlink_to(tree / "d")
        used, whole = views_module.read_tmp(str(tree))
        self.assertEqual((whole, 50000 <= used < 120000), (True, True))
        self.assertEqual(views_module.read_tmp(str(tree), limit=1000)[1], True)
        self.assertEqual(views_module.read_tmp(str(tree), seconds=-1)[1], False)
        self.assertEqual(views_module.read_tmp(str(tree / "none")), (0, False))


    def test_report(self):
        rig = self.rig
        log = rig.state / "status-page" / "log.jsonl"
        log.parent.mkdir(parents=True)
        ts = (NOW - datetime.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        rows = [{"ts": ts, "action": "once", "outcome": "ok", "lines": 20, "check_failed": 1, "gh_calls": 10, "duration_s": 3.0}]
        log.write_text("".join(json.dumps(r) + "\n" for r in rows))
        r = rig.feed("--report")
        self.assertEqual(r.returncode, 0, r.stdout)
        rows.append({**rows[0], "check_failed": 3, "gh_calls": 55, "duration_s": 21.0})
        log.write_text("".join(json.dumps(r) + "\n" for r in rows))
        r = rig.feed("--report")
        self.assertEqual(r.returncode, 1)
        self.assertEqual([l.endswith("OVER") for l in r.stdout.splitlines()], [True, True, True])
        last = rig.log()[-1]
        self.assertEqual((last["action"], last["outcome"], last["exit"], last["gh_calls_hour"]), ("report", "failed", 1, 65))

    def test_loop_start_stop(self):
        rig = self.rig
        rig.view([ask(1)])
        env = {"STATUS_PAGE_LOOP_SECONDS": "1"}
        pid_file = rig.state / "status-page" / "loop.pid"
        started = rig.feed("--loop", env=env, timeout=10)
        self.assertEqual(started.returncode, 0, started.stderr)
        pid = int(started.stdout)
        self.assertEqual(int(pid_file.read_text()), pid)
        self.addCleanup(lambda: os.path.exists(f"/proc/{pid}") and os.kill(pid, 9))
        self.assertEqual(rig.feed("--loop", env=env).returncode, 2, "a second loop is refused")
        for _ in range(100):
            if "lines" in rig.server.data:
                break
            time.sleep(0.1)
        self.assertIn("lines", rig.server.data, "the loop ran the feed")
        self.assertEqual(rig.feed("--stop").returncode, 0)
        for _ in range(100):
            if not os.path.exists(f"/proc/{pid}") or Path(f"/proc/{pid}/stat").read_text().split()[2] == "Z":
                break
            time.sleep(0.1)
        self.assertTrue(not os.path.exists(f"/proc/{pid}") or Path(f"/proc/{pid}/stat").read_text().split()[2] == "Z")
        self.assertFalse(pid_file.exists())
        bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(bystander.kill)
        pid_file.write_text(str(bystander.pid))
        refused = rig.feed("--stop")
        self.assertEqual((refused.returncode, bystander.poll()), (2, None), "a stale pid file is not trusted: the other process is left alone")

    def test_page_contract(self):
        page = (SKILL / "page" / "status.html").read_text()
        calls = re.findall(r"storage\.(?:get|set|list|delete)\([^;]*?\)", page)
        self.assertTrue(calls)
        self.assertTrue(all(c.rstrip(")").rstrip().endswith("true") for c in calls), calls)
        self.assertNotIn("mock", page.lower())
        self.assertRegex(page, r"'m:' *\+")


if __name__ == "__main__":
    unittest.main()
