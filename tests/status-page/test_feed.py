"""The status page's feed, driven the way the scheduler will run it: `feed.py --once` as a process with standard input closed, a fake ledger and a fake `gh` on
disk, and a local server standing in for the page service's storage. Everything here is made up.

Run: python3 -m unittest discover -s tests/status-page -p test_feed.py
"""
import atexit
import contextlib
import datetime
import fcntl
import http.server
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import unittest
from pathlib import Path
from unittest import mock

SCRATCH = Path(tempfile.mkdtemp(prefix="status-page-test-"))
atexit.register(shutil.rmtree, SCRATCH, True)
SKILL = Path(__file__).resolve().parents[2] / "dot_local/share/agent-harness/canonical/skills/status-page"
FEED = SKILL / "scripts" / "feed.py"
NOW = datetime.datetime.now(datetime.timezone.utc)


_FEED = None
_FAKE_CODE = {}


def feed_module():
    """feed.py loaded once, to call its once() in this process. It puts its folder on sys.path and turns bytecode off at import: undo both."""
    global _FEED
    if _FEED is None:
        path, flag = list(sys.path), sys.dont_write_bytecode
        spec = importlib.util.spec_from_file_location("feed_under_test", FEED)
        _FEED = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(_FEED)
        sys.path[:], sys.dont_write_bytecode = path, flag
        sys.modules.pop("runlog", None)
    return _FEED


def fake_in_process(argv, timeout, env=None):
    """feed.py's run() for a made-up ledger or gh: the same script, the same argv and environment, run here instead of in a new process. Anything else really runs."""
    env = os.environ if env is None else env
    path = argv[0] if "/" in argv[0] else shutil.which(argv[0], path=env.get("PATH"))
    if not path or not path.startswith(str(SCRATCH)):
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL, env=env)
    code = _FAKE_CODE.get(path)
    if code is None:
        code = _FAKE_CODE[path] = compile(Path(path).read_text(), path, "exec")
    out, err, status = io.StringIO(), io.StringIO(), 0
    with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(sys, "argv", [path, *argv[1:]]), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            exec(code, {"__name__": "__main__"})
        except SystemExit as e:
            status = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
        except Exception:
            traceback.print_exc()
            status = 1
    return subprocess.CompletedProcess(argv, status, out.getvalue(), err.getvalue())


def stamp(delta=datetime.timedelta()):
    return (NOW - delta).strftime("%Y-%m-%dT%H:%M:%S.000Z")


FAKE_LEDGER = '''#!%(py)s
import json, os, sys
fix = os.environ["FAKE_FIX"]
args = sys.argv[1:]
def load(name):
    p = os.path.join(fix, name)
    return json.load(open(p)) if os.path.exists(p) else None
if args[:2] == ["list", "asks"]:
    d = load("asks.json")
    if d is None: sys.exit(1)
    if args[2:] == ["--json", "--state", "open"]: d = [a for a in d if a["state"] == "open"]
    print(json.dumps(d)); sys.exit(0)
if args[:2] == ["list", "workstreams"]:
    d = load("workstreams.json")
    if d is None: sys.exit(1)
    print(json.dumps(d)); sys.exit(0)
if args[:2] == ["list", "decisions"]:
    d = load("decisions.json")
    if d is None: sys.exit(1)
    print(json.dumps(d)); sys.exit(0)
if args[:2] == ["list", "owner-lines"]:
    d = load("owner.json")
    if d is None: print("ledger: expected one of ask|decision", file=sys.stderr); sys.exit(2)
    print(json.dumps(d)); sys.exit(0)
sys.exit(2)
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
        self.data, self.writes, self.down = {}, 0, False


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        s = self.server
        if s.down:
            self.send_response(500), self.end_headers()
            return
        assert body["shared"] is True, "the feed must use the shared scope"
        if body["op"] == "set":
            s.data[body["key"]] = body["value"]
            s.writes += 1
            out = {"key": body["key"], "shared": True, "value": body["value"]}
        elif body["op"] == "get":
            out = {"key": body["key"], "shared": True, "value": s.data.get(body["key"])}
        elif body["op"] == "delete":
            s.data.pop(body["key"], None)
            out = {"key": body["key"], "shared": True}
        else:
            out = {"keys": sorted(k for k in s.data if k.startswith(body["prefix"])), "prefix": body["prefix"], "shared": True}
        raw = json.dumps(out).encode()
        self.send_response(200), self.send_header("Content-Length", str(len(raw))), self.end_headers()
        self.wfile.write(raw)


class Rig:
    def __init__(self):
        self.dir = Path(tempfile.mkdtemp(dir=SCRATCH))
        self.fix, self.state, self.home = self.dir / "fix", self.dir / "state", self.dir / "home"
        for d in (self.fix, self.home, self.dir / "bin", self.dir / "coord" / "pane-bin"):
            d.mkdir(parents=True)
        for path, text in ((self.dir / "coord" / "pane-bin" / "ledger", FAKE_LEDGER), (self.dir / "bin" / "gh", FAKE_GH)):
            path.write_text(text % {"py": sys.executable})
            path.chmod(0o755)
        self.server = Storage()
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.put("gh.json", {})
        self.put("asks.json", [])
        self.env = {"PATH": f"{self.dir / 'bin'}:{os.environ['PATH']}", "HOME": str(self.home), "XDG_STATE_HOME": str(self.state), "FAKE_FIX": str(self.fix),
                    "COORDINATOR_STATE_DIR": str(self.dir / "coord"), "STATUS_PAGE_BASE": f"http://127.0.0.1:{self.server.server_port}", "STATUS_PAGE_ID": "page1"}

    def put(self, name, value):
        (self.fix / name).write_text(json.dumps(value))

    def feed(self, *args, env=None, timeout=60):
        return subprocess.run([sys.executable, "-I", str(FEED), *args], capture_output=True, text=True, stdin=subprocess.DEVNULL, env={**self.env, **(env or {})}, timeout=timeout)

    def once(self, real=False, env=None, timeout=60):
        """feed.py --once. Started as a process when `real`; otherwise its own main() runs here with the same environment (and the fake ledger and gh run here too)."""
        if real:
            return self.feed("--once", env=env, timeout=timeout)
        feed = feed_module()
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {**self.env, **(env or {})}, clear=True), mock.patch.object(feed, "run", fake_in_process), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            feed.log_run.__globals__["STARTED"] = time.monotonic()  # runlog's duration_s counts from the start of a run
            code = feed.main(["--once"])
        return subprocess.CompletedProcess(["feed.py", "--once"], code, out.getvalue(), err.getvalue())

    @property
    def lines(self):
        return {l["key"]: l for l in json.loads(self.server.data["lines"])["lines"]}

    def log(self):
        p = self.state / "status-page" / "log.jsonl"
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []

    def gh_calls(self):
        p = self.fix / "gh-calls"
        return p.read_text().splitlines() if p.exists() else []

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def ask(n, state="open", **kw):
    return {"id": n, "state": state, "question": f"Question {n}?", "recommendation": f"Recommendation {n}. See https://pages.example/a/{n}", "evidence": f"https://pages.example/a/{n}",
            "workstream": "ws", "at": stamp(datetime.timedelta(hours=2)), "revised_at": None, "updated_at": None, **kw}


def olrow(i, kind="done", ref=None, days=0, sentence=None):
    return {"id": i, "workstream": "ws", "kind": kind, "sentence": sentence or f"Sentence {i}.", "ref": ref, "at": stamp(datetime.timedelta(days=days, minutes=i)), "by": "t3:x"}


def pr(n, repo="o/r"):
    return {"type": "pr", "value": f"{repo}#{n}"}


class FeedTest(unittest.TestCase):
    def setUp(self):
        self.rig = Rig()
        self.addCleanup(self.rig.close)

    def test_exit_codes(self):
        rig = self.rig
        rig.put("asks.json", [ask(1)])
        lock_dir = rig.state / "status-page"
        lock_dir.mkdir(parents=True)
        (lock_dir / "lock").write_text("left by a run that was killed")
        ok = rig.once(real=True)
        self.assertEqual((ok.returncode, rig.server.writes), (0, 1), ok.stderr)
        rig.once(real=True)
        self.assertEqual(rig.server.writes, 2, "a run with nothing changed still writes, so the as-at time moves")
        before = rig.server.writes
        held = open(lock_dir / "lock", "w")
        fcntl.flock(held, fcntl.LOCK_EX)
        r = rig.once(real=True)
        self.assertEqual((r.returncode, rig.server.writes), (3, before))
        held.close()
        missing = rig.once(real=True, env={"STATUS_PAGE_ID": "", "HOME": str(rig.dir)})
        self.assertEqual((missing.returncode, rig.server.writes), (2, before))
        rig.put("asks.json", None)
        (rig.fix / "asks.json").unlink()
        self.assertEqual(rig.once(real=True).returncode, 1)
        rig.put("asks.json", [ask(1)])
        rig.server.down = True
        self.assertEqual(rig.once(real=True).returncode, 1)
        self.assertEqual([x["outcome"] for x in rig.log()], ["ok", "ok", "skipped", "refused", "failed", "failed"])

    def test_lines_from_asks_and_owner_lines(self):
        rig = self.rig
        rig.put("asks.json", [ask(1), ask(2, "answered"), ask(3, evidence=None, recommendation="Pick one.", summary="Read https://pages.example/v/3 first."), ask(4, evidence="javascript:alert(1)")])
        rig.put("owner.json", [olrow(1, "fyi"), olrow(2, "waiting"), olrow(3, "corrected"), olrow(4, "decided"), olrow(5, "running"), olrow(6, "done"), olrow(7, "done", days=15)])
        self.assertEqual(rig.once().returncode, 0)
        lines = rig.lines
        self.assertEqual(list(lines), ["ask:1", "ask:3", "ask:4", "ol:1", "ol:2", "ol:3", "ol:4", "ol:5", "ol:6"], "asks oldest first, then owner lines newest first")
        self.assertEqual((lines["ask:1"]["kind"], lines["ask:1"]["title"], lines["ask:1"]["link_url"], lines["ask:1"]["detail"]), ("need", "Question 1?", "https://pages.example/a/1", "Recommendation 1. See"))
        self.assertEqual(lines["ask:3"]["link_url"], "https://pages.example/v/3")
        self.assertNotIn("link_url", lines["ask:4"], "a link that is not http(s) is dropped")
        self.assertEqual(lines["ol:1"]["kind"], "know")
        self.assertTrue(all(l["tag"] in ("seen", "reported") and l["source"] for l in lines.values()))
        self.assertEqual({k: lines[k]["tag"] for k in ("ask:1", "ol:1", "ol:6")}, {"ask:1": "seen", "ol:1": "reported", "ol:6": "reported"})
        self.assertIn("not checked live", lines["ol:2"]["source"])
        rig.put("asks.json", [ask(3, "answered")])
        self.assertEqual(rig.once().returncode, 0)
        self.assertEqual([k for k in rig.lines if k.startswith("ask:")], [])

    def test_owner_lines_not_available(self):
        rig = self.rig
        rig.put("asks.json", [ask(1)])
        self.assertEqual(rig.once().returncode, 0)
        self.assertEqual(list(rig.lines), ["ask:1"])
        self.assertEqual(rig.log()[-1]["note"], "owner lines not available")

    def test_github_reads(self):
        rig = self.rig
        refs = [pr(n) for n in range(1, 26)]
        rig.put("gh.json", {f"pr view {n}": "MERGED" for n in range(1, 26)})
        rig.put("owner.json", [olrow(n, "done", ref=pr(n)) for n in range(1, 26)])
        self.assertEqual(rig.once().returncode, 0)
        self.assertEqual(len(rig.gh_calls()), 20)
        self.assertEqual(rig.log()[-1]["gh_calls"], 20)
        rig.once()
        self.assertEqual(len(rig.gh_calls()), 25)
        rig.once()
        self.assertEqual(len(rig.gh_calls()), 25, "a merged pull request is never read again")
        self.assertEqual(rig.lines["ol:3"]["tag"], "seen")
        self.assertRegex(rig.lines["ol:3"]["source"], r"GitHub, pr o/r#3 merged, read \d\d:\d\d UTC")
        # an open one is read again only after five minutes
        rig2 = Rig()
        self.addCleanup(rig2.close)
        rig2.put("gh.json", {"pr view 1": "OPEN"})
        rig2.put("owner.json", [olrow(1, "waiting", ref=pr(1))])
        rig2.once()
        rig2.once()
        self.assertEqual(len(rig2.gh_calls()), 1)
        self.assertNotIn("could not be read", rig2.lines["ol:1"]["source"], "a good read is not reported as a failed one")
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
        line = rig2.lines["ol:1"]
        self.assertEqual(line["tag"], "seen")
        self.assertIn("could not be read at", line["source"])
        self.assertEqual(rig2.log()[-1]["gh_unreadable"], 1)
        # a running line and its later done line name one pull request: one read for both
        rig3 = Rig()
        self.addCleanup(rig3.close)
        rig3.put("gh.json", {"pr view 5": "OPEN"})
        rig3.put("owner.json", [olrow(1, "running", ref=pr(5)), olrow(2, "done", ref=pr(5))])
        rig3.once()
        self.assertEqual(len(rig3.gh_calls()), 1)
        self.assertEqual(rig3.log()[-1]["gh_calls"], 1)
        # a done line written after the cached read of an open pull request must be judged on a fresh read, not shown as "Check failed"
        rig4 = Rig()
        self.addCleanup(rig4.close)
        rig4.put("gh.json", {"pr view 7": "OPEN"})
        rig4.put("owner.json", [olrow(1, "running", ref=pr(7))])
        rig4.once()
        rig4.put("gh.json", {"pr view 7": "MERGED"})
        rig4.put("owner.json", [olrow(1, "running", ref=pr(7)), olrow(2, "done", ref=pr(7), days=-1)])
        rig4.once()
        self.assertEqual(len(rig4.gh_calls()), 2)
        self.assertNotIn("check", rig4.lines["ol:2"])
        self.assertIn("merged", rig4.lines["ol:2"]["source"])
        # never read and unreadable: reported only
        rig2.put("owner.json", [olrow(2, "done", ref=pr(2))])
        rig2.once()
        self.assertEqual((rig2.lines["ol:2"]["tag"], "check" in rig2.lines["ol:2"]), ("reported", False))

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
                rig.put("owner.json", [olrow(i, kind, ref=ref)])
                self.assertEqual(rig.once().returncode, 0)
                self.assertEqual(rig.lines[f"ol:{i}"].get("check") == "failed", failed)
        rig.put("owner.json", [olrow(20, "done", ref={"type": "ask", "value": "7"}), olrow(21, "done", ref={"type": "ask", "value": "8"}),
                               olrow(22, "decided", ref={"type": "decision", "value": "9"}), olrow(23, "done", ref={"type": "decision", "value": "10"})])
        rig.put("asks.json", [ask(7, at=stamp(datetime.timedelta(hours=1))), ask(8, "answered")])
        rig.put("decisions.json", [{"id": 9, "voided_at": None}, {"id": 10, "voided_at": "2026-11-01T00:00:00Z"}])
        shutil.rmtree(rig.state, ignore_errors=True)
        self.assertEqual(rig.once().returncode, 0)
        self.assertEqual({k: rig.lines[k].get("check") == "failed" for k in ("ol:20", "ol:21", "ol:22", "ol:23")}, {"ol:20": True, "ol:21": False, "ol:22": False, "ol:23": True})

    def test_ledger_reads_do_not_grow_with_the_lines(self):
        rig = self.rig
        refs = [olrow(i, "done", ref={"type": "ask" if i % 2 else "decision", "value": str(i)}) for i in range(1, 41)]
        rig.put("owner.json", refs)
        rig.put("asks.json", [ask(i, "answered") for i in range(1, 41)])
        rig.put("decisions.json", [{"id": i, "voided_at": None} for i in range(1, 41)])
        self.assertEqual(rig.once().returncode, 0)
        # the open asks, the owner lines, the workstreams, every ask once, every decision once
        self.assertEqual(rig.log()[-1]["ledger_calls"], 5)
        self.assertEqual({rig.lines[f"ol:{i}"].get("check") == "failed" for i in range(1, 41)}, {False})

    def test_asks_of_paused_work_wait(self):
        rig = self.rig
        names = {"active": "Live work", "parked": "Parked work", "done": "Finished work", "hidden": "Hidden work"}
        rig.put("asks.json", [ask(1, workstream=names["active"]), ask(2, workstream=names["parked"]), ask(3, workstream=names["done"]), ask(4, workstream=names["hidden"]), ask(5, workstream=None, worker="w"), ask(6, workstream="Unknown work")])
        rig.put("workstreams.json", [{"name": "Live work", "status": "active", "hidden_at": None}, {"name": "Parked work", "status": "parked", "parked_at": "2026-11-20T00:00:00Z", "hidden_at": None},
                                     {"name": "Finished work", "status": "done", "hidden_at": None}, {"name": "Hidden work", "status": "active", "hidden_at": "2026-11-20T00:00:00Z"}])
        self.assertEqual(rig.once().returncode, 0)
        kinds = {k: rig.lines[k]["kind"] for k in rig.lines}
        self.assertEqual(kinds, {"ask:1": "need", "ask:2": "waiting", "ask:3": "waiting", "ask:4": "waiting", "ask:5": "need", "ask:6": "need"}, "an ask with no workstream, or one the ledger does not list, stays a need")
        self.assertIn("work is paused", rig.lines["ask:2"]["source"])
        self.assertEqual(rig.lines["ask:2"]["tag"], "seen")
        waiting_rev = rig.lines["ask:2"]["rev"]
        self.assertEqual((rig.log()[-1]["asks_paused"], rig.log()[-1]["workstreams_readable"]), (3, True))
        # the work is live again: the ask goes back to a need by itself
        rig.put("workstreams.json", [{"name": "Live work", "status": "active", "hidden_at": None}, {"name": "Parked work", "status": "active", "hidden_at": None}])
        self.assertEqual(rig.once().returncode, 0)
        self.assertEqual((rig.lines["ask:2"]["kind"], "work is paused" in rig.lines["ask:2"]["source"]), ("need", False))
        need_rev = rig.lines["ask:2"]["rev"]
        self.assertNotEqual(need_rev, waiting_rev)
        # parked again later: a new pause is a new revision, so a line ticked in the first pause comes back flagged
        rig.put("workstreams.json", [{"name": "Parked work", "status": "parked", "parked_at": "2026-11-28T00:00:00Z", "hidden_at": None}])
        self.assertEqual(rig.once().returncode, 0)
        self.assertEqual(rig.lines["ask:2"]["kind"], "waiting")
        self.assertNotEqual(rig.lines["ask:2"]["rev"], waiting_rev)
        # the workstream list cannot be read: every ask stays a need, and the log says so
        (rig.fix / "workstreams.json").unlink()
        self.assertEqual(rig.once().returncode, 0)
        self.assertEqual({l["kind"] for l in rig.lines.values()}, {"need"})
        self.assertEqual((rig.log()[-1]["workstreams_readable"], rig.log()[-1]["asks_paused"]), (False, 0))
        self.assertIn("workstream list not available", rig.log()[-1]["workstreams_note"])

    def test_page_actions_reach_the_log(self):
        rig = self.rig
        rig.put("asks.json", [ask(1)])
        put = lambda k, v: rig.server.data.__setitem__(k, v if isinstance(v, str) else json.dumps(v))  # noqa: E731
        put("a:1000-aaa", {"a": "seen", "n": 3, "at": 1764000000000})
        put("a:2000-bbb", {"a": "save_failed", "n": 1, "at": 1764000001000})
        put("a:3000-ccc", "not json")
        put("a:4000-ddd", {"a": "rm -rf", "n": 1, "at": 1})
        put("m:ask:1", {"r": "x", "n": 1})
        self.assertEqual(rig.once().returncode, 0)
        page = [r for r in rig.log() if r["script"] == "page"]
        self.assertEqual([(r["action"], r["outcome"], r["count"]) for r in page], [("seen", "ok", 3), ("save_failed", "failed", 1), ("unreadable", "failed", 1), ("unreadable", "failed", 1)])
        self.assertEqual(page[0]["at"], "2025-11-24T16:00:00Z")
        self.assertEqual(rig.log()[-1]["page_actions"], 4)
        self.assertEqual([k for k in rig.server.data if k.startswith("a:")], [], "each record is removed once it is logged")
        self.assertIn("m:ask:1", rig.server.data, "marks are left alone")
        self.assertEqual(rig.once().returncode, 0)
        self.assertEqual(len([r for r in rig.log() if r["script"] == "page"]), 4)

    def test_revisions(self):
        rig = self.rig
        rig.put("asks.json", [ask(1)])
        rig.put("owner.json", [olrow(1, "done", ref=pr(1))])
        rig.put("gh.json", {"pr view 1": "OPEN"})
        rig.once()
        first = dict(rig.lines)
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
        self.assertEqual(rig.lines["ol:1"]["rev"], first["ol:1"]["rev"])
        rig.put("asks.json", [ask(1, revised_at=stamp())])
        data = json.loads(reads.read_text())
        data["pr:o/r#1"]["tried_at"] -= 301
        reads.write_text(json.dumps(data))
        rig.put("gh.json", {"pr view 1": "MERGED"})
        rig.once()
        self.assertNotEqual(rig.lines["ask:1"]["rev"], first["ask:1"]["rev"])
        self.assertNotEqual(rig.lines["ol:1"]["rev"], first["ol:1"]["rev"])
        # a reopened ask changes only updated_at; it must come back
        before = rig.lines["ask:1"]["rev"]
        rig.put("asks.json", [ask(1, revised_at=stamp(), updated_at=stamp(datetime.timedelta(minutes=-3)))])
        rig.once()
        self.assertNotEqual(rig.lines["ask:1"]["rev"], before)

    def test_running_leads_show_without_an_owner_line(self):
        rig = self.rig
        fresh, old = stamp(datetime.timedelta(minutes=10)), stamp(datetime.timedelta(hours=5))
        def w(i, name, **kw):
            return {"id": i, "name": name, "status": "active", "hidden_at": None, "pane": f"t3:{i}", "state": f"State of {name}.", "last_seen": fresh, "updated_at": fresh, **kw}
        rig.put("asks.json", [])
        rig.put("workstreams.json", [w(1, "Lead A"), w(2, "Lead B", last_seen=old), w(3, "Lead C", pane=None), w(4, "Lead D", status="parked"), w(5, "Lead E", hidden_at=old),
                                     w(6, "Lead F", state=""), w(7, "Lead G"), w(8, "Lead H", state="x " * 400),
                                     w(9, "Lead I", last_seen=old), w(10, "Lead J", pane=None, conversation="t3:j"), w(11, "Lead K")])
        rig.put("owner.json", [dict(olrow(1, "running", sentence="Lead G's own line."), workstream="Lead G", at=stamp(datetime.timedelta(minutes=1))),
                               dict(olrow(2, "running", sentence="Lead K's old line."), workstream="Lead K", at=stamp(datetime.timedelta(minutes=50)))])
        self.assertEqual(rig.once().returncode, 0)
        self.assertEqual(sorted(k for k in rig.lines if k.startswith("ws:")), ["ws:1", "ws:10", "ws:11", "ws:8"],
                         "only a live lead (a pane or a conversation) with a fresh report and no owner line since it; a rename or unpark (a fresh updated_at, an old last_seen) shows nothing")
        line = rig.lines["ws:1"]
        self.assertEqual((line["kind"], line["tag"], line["ws"], line["title"]), ("running", "reported", "Lead A", "State of Lead A."))
        self.assertIn("not checked live", line["source"])
        self.assertLessEqual(len(rig.lines["ws:8"]["title"]), 240)
        self.assertIn("ol:1", rig.lines)
        # a new report is a new revision; the list cannot be read: no lead lines, nothing else breaks
        before = line["rev"]
        rig.put("workstreams.json", [w(1, "Lead A", last_seen=stamp(datetime.timedelta(minutes=2)))])
        rig.once()
        self.assertNotEqual(rig.lines["ws:1"]["rev"], before)
        (rig.fix / "workstreams.json").unlink()
        self.assertEqual(rig.once().returncode, 0)
        self.assertFalse([k for k in rig.lines if k.startswith("ws:")])

    def test_log_line(self):
        rig = self.rig
        rig.put("asks.json", [ask(1), ask(2)])
        rig.put("owner.json", [olrow(1, "done", ref=pr(1)), olrow(2, "fyi")])
        rig.put("gh.json", {"pr view 1": "OPEN"})
        rig.server.data["m:ask:9"] = "x"
        rig.once()
        line = rig.log()[-1]
        self.assertEqual({k: line[k] for k in ("script", "action", "outcome", "exit", "lines", "by_kind", "by_tag", "check_failed", "gh_calls", "marked")},
                         {"script": "feed.py", "action": "once", "outcome": "ok", "exit": 0, "lines": 4, "by_kind": {"done": 1, "know": 1, "need": 2},
                          "by_tag": {"reported": 1, "seen": 3}, "check_failed": 1, "gh_calls": 1, "marked": 1})
        self.assertIsInstance(line["duration_s"], float)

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
        rig.put("asks.json", [ask(1)])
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
