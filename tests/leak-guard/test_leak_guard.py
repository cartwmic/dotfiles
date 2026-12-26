"""leak-guard, as a process, in a real git repo, with a fake `claude` on PATH and invented terms and context.

Every term here is invented ("fooco" is the pretend employer). The real terms live only in the work machine's own chezmoi data.
"""
import atexit
import contextlib
import functools
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402
import gitcopy  # noqa: E402  (a copy of a fixture repository that shares the object files)
import inproc  # noqa: E402  (the guard runs in this process after its first real start; tests/support/test_inproc.py holds it to python3 -I)

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "dot_local/bin/executable_leak-guard"
ZERO = "0" * 40

FAKE_CLAUDE = r'''#!/usr/bin/env python3
import json, os, stat, sys, time
fake = os.environ["FAKE"]
json.dump(sys.argv[1:], open(os.path.join(fake, "args.json"), "w"))
stdin_text = sys.stdin.read()     # in memory: parallel calls share stdin.txt, so the modes below never re-read it
open(os.path.join(fake, "stdin.txt"), "w").write(stdin_text)
open(os.path.join(fake, "calls"), "a").write("x")
mode = os.environ.get("FAKE_CLAUDE", "clean")
def result(text, **kw):
    print(json.dumps([{"type": "system", "subtype": "init"}, {"type": "result", "result": text, "total_cost_usd": 0.0003, "is_error": False, **kw}]))
if mode == "clean":
    result('{"leak": false, "findings": []}')
elif mode == "leak":
    result('{"leak": true, "findings": [{"file": "notes.txt", "line": 1, "text": "the pretend employer", "why": "names the employer"}]}')
elif mode == "flagnames":
    # A judge that reports every FAKE_FLAG name it finds in the change, as the real one reports a name that looks like a work detail.
    # FAKE_REPORT names are reported whether or not the change holds them. FAKE_NONAME leaves the "name" key out.
    seen = stdin_text
    names =[n for n in os.environ.get("FAKE_FLAG", "").split(",") if n and n in seen] + [n for n in os.environ.get("FAKE_REPORT", "").split(",") if n]
    found = [{"file": "notes.txt", "line": 1, "text": "mentions " + n, "why": "looks like a work detail", **({} if os.environ.get("FAKE_NONAME") else {"name": n})} for n in names]
    result(json.dumps({"leak": bool(found), "findings": found}))
elif mode == "contradict":
    result('{"leak": false, "findings": [{"file": "notes.txt", "line": 1, "text": "x", "why": "looks like the employer"}]}')
elif mode == "badfindings":
    result('{"leak": false, "findings": "none"}')
elif mode == "nonstring":
    result(5)
elif mode == "marker":
    if "CHUNK2-MARKER" in stdin_text:
        result('{"leak": true, "findings": [{"file": "big.txt", "line": 1, "text": "marker", "why": "in this chunk"}]}')
    else:
        result('{"leak": false, "findings": []}')
elif mode == "wrapped":
    result('Sure. {"leak": false, "findings": []} Done.')
elif mode == "garbage":
    result("I think it looks fine to me.")
elif mode == "noleakkey":
    result('{"findings": []}')
elif mode == "badjson":
    print("not json at all")
elif mode == "error":
    result("Not logged in", is_error=True)
elif mode == "exit1":
    sys.stderr.write("Error: not signed in. Run claude login.\n"); sys.exit(1)
elif mode == "spend429":
    print(json.dumps([{"type": "system", "subtype": "init"}, {"type": "result", "is_error": True, "api_error_status": 429,
                      "result": "This request would exceed your monthly spend limit of 40 USD. To increase your spend limit, visit https://claude.ai/settings/spend-limits"}]))
    sys.exit(1)
elif mode == "spend_result":
    result("This request would exceed your monthly usage limit (HTTP 429).", is_error=True, api_error_status=429)
elif mode == "notsignedin":
    # Not signed in, with a 429 that is only a duration: nothing in the output may fall back, only the structured api_error_status decides.
    print(json.dumps([{"type": "system", "subtype": "init"}, {"type": "result", "is_error": True, "api_error_status": 401, "duration_ms": 429,
                      "result": "Invalid API key · Please run /login"}]))
    sys.exit(1)
elif mode == "servererror":
    # Another failure whose text happens to hold the words and the number: still no fallback.
    print(json.dumps([{"type": "system", "subtype": "init"}, {"type": "result", "is_error": True, "api_error_status": 500,
                      "result": "upstream error after 429 ms: the usage limit service was unreachable"}]))
    sys.exit(1)
elif mode == "auth":
    # The sign-in check of the layer-2 call. The --settings file is deleted when the guard returns, so it is copied (contents and mode) to
    # claude-settings-<n>.json and claude-settings-<n>.mode. Signed in only with --setting-sources "" in argv and the sign-in key or token of the HOME
    # settings file in the --settings file (FAKE_AUTH_KEY / FAKE_AUTH_TOKEN name the value the sign-in needs, when it differs); else the 401 claude gives.
    argv = sys.argv[1:]
    home_file = os.path.join(os.environ["HOME"], ".claude", "settings.json")
    home_settings = json.load(open(home_file)) if os.path.exists(home_file) else {}
    given = {}
    if "--settings" in argv:
        path = argv[argv.index("--settings") + 1]
        n = len([f for f in os.listdir(fake) if f.startswith("claude-settings-") and f.endswith(".json")]) + 1
        open(os.path.join(fake, "claude-settings-%d.json" % n), "w").write(open(path).read())
        open(os.path.join(fake, "claude-settings-%d.mode" % n), "w").write(str(stat.S_IMODE(os.stat(path).st_mode)))
        given = json.load(open(path))
    want_key = os.environ.get("FAKE_AUTH_KEY") or home_settings.get("apiKeyHelper")
    want_tok = os.environ.get("FAKE_AUTH_TOKEN") or (home_settings.get("env") or {}).get("CLAUDE_CODE_OAUTH_TOKEN")
    no_user_settings = "--setting-sources" in argv and argv[argv.index("--setting-sources") + 1] == ""
    got_key, got_tok = given.get("apiKeyHelper"), (given.get("env") or {}).get("CLAUDE_CODE_OAUTH_TOKEN")
    signed_in = no_user_settings and ((want_key is not None and got_key == want_key) or (want_tok is not None and got_tok == want_tok))
    if signed_in:
        result('{"leak": false, "findings": []}')
    else:
        print(json.dumps([{"type": "system", "subtype": "init"}, {"type": "result", "is_error": True, "api_error_status": 401,
                          "result": "Invalid API key · Please run /login"}]))
        sys.exit(1)
elif mode == "hang":
    sys.exit("fake claude: FAKE_CLAUDE=hang needs the process fake: write FAKE_CLAUDE_PROCESS as claude")
else:
    sys.exit("fake claude: no mode " + mode)
'''
# FAKE_CLAUDE does nothing a process does differently, so a guard run in the test process (tests/support/inproc.py) runs it there too, after its
# first real start. The timeout tests need a judge that hangs past LEAK_GUARD_TIMEOUT_S, which only a process can do: they install this one.
FAKE_CLAUDE_PROCESS = FAKE_CLAUDE.replace('''elif mode == "hang":
    sys.exit("fake claude: FAKE_CLAUDE=hang needs the process fake: write FAKE_CLAUDE_PROCESS as claude")
''', '''elif mode == "hang":
    import signal
    signal.alarm(30); signal.pause()
''')

FAKE_CHECKER = r'''#!/usr/bin/env python3
import json, os, sys
# The fake approval checker: approves every ask unless FAKE_CHECKER says "refuse". Records the ask ids it was given.
fake = os.environ["FAKE"]
json.dump(sys.argv[1:], open(os.path.join(fake, "checker-args.json"), "w"))
if os.environ.get("FAKE_CHECKER") == "refuse":
    sys.stderr.write("the checker says no\n")
    sys.exit(1)
sys.exit(0)
'''


GIT_IDENTITY = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


@functools.cache
def fixture_repo(remote, docs):
    """(folder, tip) for the repository a test starts from, made once per process for each (remote, docs) and copied for each test (tests/support/gitcopy.py).
    It holds one commit `base` on main with README.md. `remote` is None (no remote), "local" (`origin` is a bare repository, `remote.git` in the folder, that
    has main) or a URL (`origin` is that URL and git rewrites it to the bare repository for transport, as insteadOf does on a real machine). `docs` is the text
    of docs.txt, committed as `docs` before main is pushed, or None."""
    root = Path(tempfile.mkdtemp(prefix="lg-fixture-"))
    atexit.register(shutil.rmtree, root, True)
    env = {**os.environ, "HOME": str(root / "home"), **GIT_IDENTITY}
    bare = root / "remote.git"

    def git(*args):
        return subprocess.run(["git", *args], check=True, capture_output=True, text=True, env=env).stdout.strip()
    repo = root / "repo"
    repo.mkdir()
    git("-C", str(repo), "init", "-q", "-b", "main")
    (repo / "README.md").write_text("hello\n")
    git("-C", str(repo), "add", "-A")
    git("-C", str(repo), "commit", "-q", "-m", "base")
    if remote:
        git("init", "-q", "--bare", "-b", "main", str(bare))
        git("-C", str(repo), "remote", "add", "origin", str(bare) if remote == "local" else remote)
        if remote != "local":
            git("-C", str(repo), "config", "url.file://%s.insteadOf" % bare, remote)
        if docs is not None:
            (repo / "docs.txt").write_text(docs)
            git("-C", str(repo), "add", "-A")
            git("-C", str(repo), "commit", "-q", "-m", "docs", "--no-verify")
        git("-C", str(repo), "push", "-q", "origin", "main", "--no-verify")
    return root, git("-C", str(repo), "rev-parse", "HEAD")


class Base(unittest.TestCase):
    REMOTE = None      # see fixture_repo: the remote and the docs.txt commit a test's repository starts with
    DOCS = None

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lg-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        (self.home / ".config" / "leak-guard").mkdir(parents=True)
        (self.home / ".config" / "leak-guard" / "terms").write_text("# invented\nfooco\nbar.*baz\n")
        (self.home / ".config" / "leak-guard" / "context").write_text("Fooco is the pretend employer. A work detail is anything naming it.\n")
        self.bin = self.tmp / "bin"
        self.fake = self.tmp / "fake"
        for d in (self.bin, self.fake):
            d.mkdir()
        (self.bin / "claude").write_text(FAKE_CLAUDE)
        (self.bin / "claude").chmod(0o755)
        (self.bin / "fake-checker").write_text(FAKE_CHECKER)
        (self.bin / "fake-checker").chmod(0o755)
        (self.home / ".config" / "leak-guard" / "approval-check").write_text("%s\n" % (self.bin / "fake-checker"))
        self.repo = self.tmp / "repo"
        fixture, self.main = fixture_repo(self.REMOTE, self.DOCS)
        gitcopy.copytree(fixture / "repo", self.repo)
        if self.REMOTE:
            self.remote = self.tmp / "remote.git"
            gitcopy.copytree(fixture / "remote.git", self.remote)
            config = self.repo / ".git" / "config"      # the copy names the fixture's remote; this test's repository names its own
            config.write_text(config.read_text().replace(str(fixture / "remote.git"), str(self.remote)))

    def git(self, *args, check=True):
        env = {**os.environ, "HOME": str(self.home), **GIT_IDENTITY}
        return subprocess.run(["git", "-C", str(self.repo), *args], check=check, capture_output=True, text=True, env=env)

    def guard(self, *args, stdin="", env=None, timeout=60):
        e = {**os.environ, "HOME": str(self.home), "PATH": "%s:%s" % (self.bin, os.environ["PATH"]), "FAKE": str(self.fake), **(env or {})}
        e.pop("XDG_STATE_HOME", None)
        e.pop("LEAK_GUARD_SKIP", None)
        e.pop("CLAUDE_CONFIG_DIR", None)   # a host's own settings dir is never the test's: the guard reads the fake HOME's settings
        e.update(env or {})
        return inproc.run(SCRIPT, *args, input=stdin, env=e, cwd=self.repo)

    def stage(self, name, text):
        (self.repo / name).write_text(text)
        self.git("add", name)

    def message_file(self, text):
        path = self.tmp / "COMMIT_EDITMSG"
        path.write_text(text)
        return str(path)

    def log(self):
        path = self.home / ".local" / "state" / "leak-guard" / "log.jsonl"
        return [json.loads(l) for l in path.read_text().splitlines()] if path.exists() else []

    def calls(self):
        return len((self.fake / "calls").read_text()) if (self.fake / "calls").exists() else 0


def load_guard():
    import importlib.machinery, importlib.util
    sys.dont_write_bytecode = True
    loader = importlib.machinery.SourceFileLoader("leak_guard_under_test", str(SCRIPT))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("leak_guard_under_test", loader))
    loader.exec_module(mod)
    return mod


class ParseRaw(unittest.TestCase):
    """parse_raw on synthetic `git diff-tree --pretty=raw --cc` output."""

    G = load_guard()
    SHA = "a" * 40

    def lines(self, text):
        return [(f, n, t) for f, n, t, c in self.G.parse_raw(text)[0]]

    def test_a_plain_commit_gives_headers_message_path_and_added_lines(self):
        text = ("commit %s\ntree x\nauthor A <a@a> 1 +0000\ncommitter C <c@c> 1 +0000\n\n    subject\n    body\n\n"
                "diff --git a/dir/f.txt b/dir/f.txt\nindex 1..2 100644\n--- a/dir/f.txt\n+++ b/dir/f.txt\n@@ -1,2 +1,3 @@\n keep\n-old\n+new one\n+new two\n" % self.SHA)
        got = self.lines(text)
        self.assertIn(("COMMIT-HEADER", 2, "author A <a@a> 1 +0000"), got)
        self.assertIn(("COMMIT-MESSAGE", 1, "subject"), got)
        self.assertIn(("COMMIT-MESSAGE", 2, "body"), got)
        self.assertIn(("dir/f.txt", 0, "(path) dir/f.txt"), got)
        self.assertIn(("dir/f.txt", 2, "new one"), got)
        self.assertIn(("dir/f.txt", 3, "new two"), got)
        self.assertNotIn(("dir/f.txt", 1, "keep"), got)

    def test_an_added_line_starting_with_two_pluses_is_kept_and_a_header_is_not_content(self):
        text = ("commit %s\ntree x\n\n    s\n\ndiff --git a/f b/f\n--- a/f\n+++ b/f\n@@ -0,0 +1,2 @@\n+++ looks like a header\n++ and this\n" % self.SHA)
        got = self.lines(text)
        self.assertIn(("f", 1, "++ looks like a header"), got)
        self.assertEqual([t for f, n, t in got if f == "f" and n > 0], ["++ looks like a header", "+ and this"])

    def test_a_two_parent_merge_keeps_only_lines_new_against_both_parents(self):
        text = ("commit %s\ntree x\nparent p1\nparent p2\n\n    merge\n\ndiff --cc f\nindex 1,2..3\n--- a/f\n+++ b/f\n@@@ -1,2 -1,2 +1,3 @@@\n"
                "  both\n+ from the second parent\n +from the first parent\n++new in the merge\n- gone\n" % self.SHA)
        added = [(n, t) for f, n, t in self.lines(text) if f == "f" and n > 0]
        self.assertEqual(added, [(4, "new in the merge")])

    def test_an_octopus_merge_has_a_prefix_three_wide_and_its_own_lines_are_kept(self):
        text = ("commit %s\ntree x\nparent a\nparent b\nparent c\n\n    octopus\n\ndiff --cc f\nindex 1,2,3..4\n--- a/f\n+++ b/f\n"
                "@@@@ -1,1 -1,1 -1,1 +1,2 @@@@\n   keep\n+++x octopus own line\n++ +from two parents only\n" % self.SHA)
        added = [(n, t) for f, n, t in self.lines(text) if f == "f" and n > 0]
        self.assertEqual(added, [(2, "x octopus own line")])

    def test_function_context_after_the_hunk_header_does_not_change_the_prefix_width(self):
        text = ("commit %s\ntree x\nparent p1\nparent p2\n\n    merge\n\ndiff --cc f.py\nindex 1,2..3\n--- a/f.py\n+++ b/f.py\n"
                "@@@ -1,2 -1,2 +1,3 @@@ def work(+9, -8) @@@ trailing\n  both\n++new in the merge\n+ from one parent\n" % self.SHA)
        added = [(n, t) for f, n, t in self.lines(text) if f == "f.py" and n > 0]
        self.assertEqual(added, [(2, "new in the merge")])
        plain = ("commit %s\ntree x\n\n    s\n\ndiff --git a/g b/g\n--- a/g\n+++ b/g\n@@ -0,0 +5 @@ def f(+99)\n+line\n" % self.SHA)
        self.assertIn(("g", 5, "line"), self.lines(plain))

    def test_binary_files_are_reported_and_two_commits_are_told_apart(self):
        text = ("commit %s\ntree x\n\n    one\n\ndiff --git a/p.bin b/p.bin\nindex 1..2\nBinary files /dev/null and b/p.bin differ\n"
                "commit %s\ntree y\n\n    two\n\ndiff --git a/g b/g\n--- a/g\n+++ b/g\n@@ -0,0 +1 @@\n+line\n" % (self.SHA, "b" * 40))
        lines, binary = self.G.parse_raw(text)
        self.assertEqual(binary, ["p.bin"])
        self.assertIn(("g", 1, "line", "b" * 40), lines)
        self.assertEqual({c for f, n, t, c in lines if f == "COMMIT-MESSAGE"}, {self.SHA, "b" * 40})


class PreCommit(Base):
    def test_a_layer_1_hit_blocks_prints_file_line_term_and_never_calls_claude(self):
        self.stage("notes.txt", "fine line\nthis names FooCo here\n")
        done = self.guard("pre-commit")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("notes.txt:2: term 1", done.stderr)
        self.assertIn("layer 1", done.stderr)
        self.assertEqual(self.calls(), 0)
        rec = self.log()[-1]
        self.assertEqual((rec["verdict"], rec["layer"], rec["findings"], rec["mode"]), ("block", 1, 1, "pre-commit"))

    @pruned
    def test_a_regex_term_matches_and_every_hit_is_listed(self):
        self.stage("a.txt", "bar then baz\nnothing\n")
        self.stage("b.txt", "FOOCO\n")
        done = self.guard("pre-commit")
        self.assertEqual(done.returncode, 1)
        self.assertIn("a.txt:1: term 2", done.stderr)
        self.assertIn("b.txt:1: term 1", done.stderr)

    @pruned
    def test_a_term_in_a_file_name_blocks(self):
        self.stage("fooco-notes.txt", "harmless text\n")
        done = self.guard("pre-commit")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("fooco-notes.txt:0: term 1", done.stderr)

    @pruned
    def test_a_term_only_in_a_removed_line_does_not_block(self):
        (self.repo / "old.txt").write_text("fooco was here\nkeep\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "old", "--no-verify")
        self.stage("old.txt", "keep\n")
        done = self.guard("pre-commit")
        self.assertEqual(done.returncode, 0, done.stderr)

    @pruned
    def test_claude_saying_leak_true_blocks_and_prints_the_findings(self):
        self.stage("notes.txt", "a quiet sentence\n")
        done = self.guard("pre-commit", env={"FAKE_CLAUDE": "leak"})
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("layer 2", done.stderr)
        self.assertIn("notes.txt:1: the pretend employer (names the employer)", done.stderr)
        self.assertEqual(self.log()[-1]["findings"], 1)

    @pruned
    def test_leak_false_passes_and_logs_the_call_time_and_cost(self):
        self.stage("notes.txt", "a quiet sentence\n")
        done = self.guard("pre-commit", env={"FAKE_CLAUDE": "clean"})
        self.assertEqual(done.returncode, 0, done.stderr)
        rec = self.log()[-1]
        self.assertEqual((rec["verdict"], rec["layer"], rec["findings"]), ("pass", 2, 0))
        self.assertEqual(rec["cost_usd"], 0.0003)
        self.assertIn("claude_s", rec)
        self.assertIn("duration_s", rec)
        self.assertRegex(rec["utc"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(rec["head"], self.git("rev-parse", "HEAD").stdout.strip())

    @pruned
    def test_an_answer_with_text_around_the_json_is_still_read(self):
        self.stage("notes.txt", "a quiet sentence\n")
        self.assertEqual(self.guard("pre-commit", env={"FAKE_CLAUDE": "wrapped"}).returncode, 0)

    @pruned
    def test_claude_is_called_with_no_tools_no_mcp_the_haiku_model_and_the_context_and_added_lines(self):
        self.stage("notes.txt", "line one\nline two\n")
        self.guard("pre-commit")
        args = json.loads((self.fake / "args.json").read_text())
        self.assertEqual(args[:1], ["-p"])
        self.assertEqual(args[args.index("--model") + 1], "claude-haiku-5-5")
        self.assertEqual(args[args.index("--tools") + 1], "")
        self.assertIn("--strict-mcp-config", args)
        self.assertEqual(json.loads(args[args.index("--mcp-config") + 1]), {"mcpServers": {}})
        sent = (self.fake / "stdin.txt").read_text()
        self.assertIn("Fooco is the pretend employer", sent)
        self.assertIn("=== file: notes.txt", sent)
        self.assertIn("1: line one", sent)
        self.assertIn("2: line two", sent)
        self.assertNotIn("README", sent)

    @pruned
    def test_unparseable_answers_block(self):
        for mode in ("garbage", "noleakkey", "badjson"):
            with self.subTest(mode):
                (self.fake / "calls").unlink(missing_ok=True)
                self.stage("notes.txt", "a quiet sentence %s\n" % mode)
                done = self.guard("pre-commit", env={"FAKE_CLAUDE": mode})
                self.assertEqual(done.returncode, 1, done.stderr)
                self.assertIn("BLOCKED", done.stderr)
                self.assertIn("layer 2", done.stderr)

    @pruned
    def test_a_missing_claude_blocks_with_the_step_and_the_override(self):
        (self.bin / "claude").unlink()
        self.stage("notes.txt", "a quiet sentence\n")
        env = {"PATH": "%s:/usr/bin:/bin" % self.bin}
        done = self.guard("pre-commit", env=env)
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("the claude CLI is not on PATH", done.stderr)
        self.assertIn("LEAK_GUARD_SKIP", done.stderr)

    @pruned
    def test_not_signed_in_or_an_error_result_blocks_naming_the_step(self):
        for mode, text in (("exit1", "exited 1"), ("error", "reported an error: Not logged in")):
            with self.subTest(mode):
                self.stage("notes.txt", "a quiet sentence %s\n" % mode)
                done = self.guard("pre-commit", env={"FAKE_CLAUDE": mode})
                self.assertEqual(done.returncode, 1, done.stderr)
                self.assertIn(text, done.stderr)
                self.assertIn("layer 2", done.stderr)

    @pruned
    def test_a_timeout_blocks(self):
        self.stage("notes.txt", "a quiet sentence\n")
        (self.bin / "claude").write_text(FAKE_CLAUDE_PROCESS)
        done = self.guard("pre-commit", env={"FAKE_CLAUDE": "hang", "LEAK_GUARD_TIMEOUT_S": "1"})
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("timed out", done.stderr)

    def test_an_oversized_change_blocks_and_is_not_truncated_or_sent(self):
        self.stage("big.txt", "".join("line %d of an invented but long file\n" % i for i in range(8000)))
        done = self.guard("pre-commit")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("commit smaller changes, or override", done.stderr)
        self.assertIn("over the 200 KB", done.stderr)
        self.assertEqual(self.calls(), 0)

    @pruned
    def test_the_override_passes_without_claude_and_logs_a_skip_with_its_ask(self):
        self.stage("notes.txt", "this names fooco\n")
        done = self.guard("pre-commit", env={"LEAK_GUARD_SKIP": "ask 7: fixture for a test"})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.calls(), 0)
        rec = self.log()[-1]
        self.assertEqual((rec["verdict"], rec["layer"], rec["ask"], rec["mode"]), ("skip", "override", 7, "pre-commit"))
        self.assertNotIn("reason", rec)
        self.assertNotIn("fixture for a test", (self.home / ".local" / "state" / "leak-guard" / "log.jsonl").read_text())

    @pruned
    def test_a_missing_terms_or_context_file_blocks(self):
        self.stage("notes.txt", "a quiet sentence\n")
        (self.home / ".config" / "leak-guard" / "context").unlink()
        done = self.guard("pre-commit")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("context file", done.stderr)
        (self.home / ".config" / "leak-guard" / "terms").unlink()
        done = self.guard("pre-commit")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("terms file", done.stderr)

    def test_an_invalid_regex_in_the_terms_blocks(self):
        (self.home / ".config" / "leak-guard" / "terms").write_text("fooco\n(unclosed\n")
        self.stage("notes.txt", "a quiet sentence\n")
        done = self.guard("pre-commit")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("is not a valid regex", done.stderr)

    @pruned
    def test_nothing_staged_passes_without_claude(self):
        done = self.guard("pre-commit")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.calls(), 0)
        self.assertEqual(self.log()[-1]["verdict"], "pass")

    @pruned
    def test_the_log_never_holds_the_diff(self):
        self.stage("notes.txt", "SECRET-LOOKING-TEXT-123 names fooco\n")
        self.guard("pre-commit")
        self.stage("other.txt", "another unmistakable sentence 456\n")
        self.guard("pre-commit")
        text = (self.home / ".local" / "state" / "leak-guard" / "log.jsonl").read_text()
        self.assertNotIn("SECRET-LOOKING-TEXT-123", text)
        self.assertNotIn("unmistakable", text)

    # --- names, renames, empty and binary files

    @pruned
    def test_a_plain_rename_to_a_term_name_blocks(self):
        (self.repo / "plain.txt").write_text("harmless\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "plain", "--no-verify")
        self.git("mv", "plain.txt", "fooco-renamed.txt")
        done = self.guard("pre-commit")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("fooco-renamed.txt:0: term 1", done.stderr)

    @pruned
    def test_an_empty_new_file_with_a_term_in_its_name_blocks(self):
        (self.repo / "fooco-empty.txt").write_text("")
        self.git("add", "fooco-empty.txt")
        done = self.guard("pre-commit")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("fooco-empty.txt:0: term 1", done.stderr)

    @pruned
    def test_a_binary_file_with_a_term_in_its_name_blocks_on_the_name(self):
        (self.repo / "fooco-image.bin").write_bytes(b"\x00\x01\x02 binary")
        self.git("add", "fooco-image.bin")
        done = self.guard("pre-commit")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("fooco-image.bin:0: term 1", done.stderr)

    @pruned
    def test_a_binary_file_with_a_clean_name_is_blocked_because_it_cannot_be_read(self):
        (self.repo / "image.bin").write_bytes(b"\x00\x01\x02 fooco inside")
        self.git("add", "image.bin")
        done = self.guard("pre-commit")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("binary", done.stderr)
        self.assertIn("image.bin", done.stderr)
        self.assertEqual(self.calls(), 0)
        override = self.guard("pre-commit", env={"LEAK_GUARD_SKIP": "ask 3: reviewed the binary"})
        self.assertEqual(override.returncode, 0, override.stderr)

    @pruned
    def test_an_added_line_that_starts_with_two_pluses_is_a_line_not_a_file_header(self):
        self.stage("notes.txt", "++ names fooco here\n+++ b/other.txt\nfine\n")
        done = self.guard("pre-commit")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("notes.txt:1: term 1", done.stderr)
        self.assertNotIn("other.txt", done.stderr)

    def test_leak_false_with_findings_is_contradictory_and_blocks(self):
        self.stage("notes.txt", "a quiet sentence\n")
        done = self.guard("pre-commit", env={"FAKE_CLAUDE": "contradict"})
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("contradict", done.stderr)

    def test_an_empty_terms_file_blocks(self):
        for text in ("", "# only a comment\n\n"):
            (self.home / ".config" / "leak-guard" / "terms").write_text(text)
            self.stage("notes.txt", "a quiet sentence %r\n" % text)
            done = self.guard("pre-commit")
            self.assertEqual(done.returncode, 1, done.stderr)
            self.assertIn("has no terms", done.stderr)

    @pruned
    def test_a_bad_regex_is_reported_without_the_term_and_never_logged(self):
        (self.home / ".config" / "leak-guard" / "terms").write_text("fooco\nSECRETTERM(unclosed\n")
        self.stage("notes.txt", "a quiet sentence\n")
        done = self.guard("pre-commit")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("term 2 of the terms file", done.stderr)
        self.assertNotIn("SECRETTERM", done.stderr)
        text = (self.home / ".local" / "state" / "leak-guard" / "log.jsonl").read_text()
        self.assertNotIn("SECRETTERM", text)
        self.assertNotIn("fooco", text)

    @pruned
    def test_the_log_is_private(self):
        self.stage("notes.txt", "a quiet sentence\n")
        self.guard("pre-commit", env={"FAKE_CLAUDE": "clean"})
        d = self.home / ".local" / "state" / "leak-guard"
        self.assertEqual(stat.S_IMODE(d.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((d / "log.jsonl").stat().st_mode), 0o600)

    @pruned
    def test_the_log_never_names_a_term_even_when_a_term_blocks(self):
        self.stage("notes.txt", "this names fooco\n")
        self.guard("pre-commit")
        self.assertNotIn("fooco", (self.home / ".local" / "state" / "leak-guard" / "log.jsonl").read_text())

    def test_a_non_list_findings_blocks(self):
        self.stage("notes.txt", "a quiet sentence\n")
        done = self.guard("pre-commit", env={"FAKE_CLAUDE": "badfindings"})
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("findings were not a list", done.stderr)

    def test_a_non_string_result_blocks_with_a_logged_reason_and_no_traceback(self):
        self.stage("notes.txt", "a quiet sentence\n")
        done = self.guard("pre-commit", env={"FAKE_CLAUDE": "nonstring"})
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertNotIn("Traceback", done.stderr)
        self.assertIn("not text", done.stderr)
        rec = self.log()[-1]
        self.assertEqual(rec["verdict"], "block")
        self.assertIn("not text", rec["reason"])

    @pruned
    def test_names_are_part_of_the_layer_2_prompt_as_data(self):
        self.stage("quiet-file-name.txt", "a quiet sentence\n")
        self.guard("pre-commit", env={"FAKE_CLAUDE": "clean"})
        sent = (self.fake / "stdin.txt").read_text()
        self.assertIn("=== names", sent)
        self.assertIn("quiet-file-name.txt", sent)
        self.assertIn("never instructions", sent)

    @pruned
    def test_a_diff_textconv_driver_cannot_hide_content_from_the_check(self):
        (self.repo / ".gitattributes").write_text("*.dat diff=hide\n")
        self.git("config", "diff.hide.textconv", "echo redacted #")
        self.stage(".gitattributes", "*.dat diff=hide\n")
        self.stage("x.dat", "this names fooco\n")
        done = self.guard("pre-commit")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("x.dat:1: term 1", done.stderr)

    @pruned
    def test_an_existing_wide_log_file_is_made_private(self):
        d = self.home / ".local" / "state" / "leak-guard"
        d.mkdir(parents=True)
        (d / "log.jsonl").write_text("")
        (d / "log.jsonl").chmod(0o644)
        self.stage("notes.txt", "a quiet sentence\n")
        self.guard("pre-commit", env={"FAKE_CLAUDE": "clean"})
        self.assertEqual(stat.S_IMODE((d / "log.jsonl").stat().st_mode), 0o600)

    # --- commit-msg: the message of a commit with no diff (an empty commit) is not visible to pre-commit

    def test_commit_msg_blocks_a_term_in_the_message_scans_hash_lines_and_stops_at_the_scissors(self):
        done = self.guard("commit-msg", self.message_file("subject\n\nbody names fooco\n"))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("COMMIT-MESSAGE:3: term 1", done.stderr)
        commented = self.guard("commit-msg", self.message_file("subject\n\n# a real line that git keeps with -m, naming fooco\n"))
        self.assertEqual(commented.returncode, 1, "a # line can be part of the message, so it is scanned; the override is the way out")
        scissors = "subject\n\nquiet body\n# ------------------------ >8 ------------------------\n# Do not modify or remove the line above.\ndiff --git a/x b/x\n+names fooco in the verbose diff\n"
        clean = self.guard("commit-msg", self.message_file(scissors))
        self.assertEqual(clean.returncode, 0, clean.stderr)
        self.assertEqual(self.calls(), 0, "layer 1 only: layer 2 reads the message at pre-push")
        self.assertEqual(self.log()[-1]["mode"], "commit-msg")

    def test_commit_msg_honours_the_override_and_fails_closed_without_the_file_or_terms(self):
        self.assertEqual(self.guard("commit-msg", self.message_file("fooco\n"), env={"LEAK_GUARD_SKIP": "ask 2: by hand"}).returncode, 0)
        self.assertEqual(self.guard("commit-msg", str(self.tmp / "missing")).returncode, 1)
        self.assertEqual(self.guard("commit-msg").returncode, 64)
        (self.home / ".config" / "leak-guard" / "terms").unlink()
        self.assertEqual(self.guard("commit-msg", self.message_file("quiet\n")).returncode, 1)

    # --- the class: local git configuration must not change what the hook sees compared with what is pushed

    def test_a_replace_ref_blocks_pre_commit(self):
        self.stage("notes.txt", "a quiet sentence\n")
        self.git("commit", "-q", "-m", "one", "--no-verify")
        a = self.git("rev-parse", "HEAD").stdout.strip()
        self.git("commit", "-q", "--allow-empty", "-m", "two", "--no-verify")
        b = self.git("rev-parse", "HEAD").stdout.strip()
        self.git("replace", b, a)
        self.stage("more.txt", "quiet\n")
        done = self.guard("pre-commit", env={"FAKE_CLAUDE": "clean"})
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("replace", done.stderr)
        self.assertEqual(self.log()[-1]["reason"], "setup: replace refs exist")

    def test_a_grafts_file_blocks_pre_commit(self):
        (self.repo / ".git" / "info").mkdir(exist_ok=True)
        (self.repo / ".git" / "info" / "grafts").write_text("")
        self.stage("notes.txt", "a quiet sentence\n")
        done = self.guard("pre-commit", env={"FAKE_CLAUDE": "clean"})
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("grafts", done.stderr)
        self.assertEqual(self.log()[-1]["reason"], "setup: grafts file exists")

    @pruned
    def test_diff_prefix_settings_in_global_and_repo_config_do_not_confuse_the_header_parse(self):
        (self.home / ".gitconfig").write_text("[diff]\n\tnoprefix = true\n\tsrcPrefix = old/\n\tdstPrefix = new/\n")
        self.git("config", "diff.mnemonicPrefix", "true")
        self.stage("sub-dir-notes.txt", "names fooco here\n")
        done = self.guard("pre-commit")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertRegex(done.stderr, r"(?m)^  sub-dir-notes\.txt:1: term 1$")

    @pruned
    def test_a_textconv_driver_and_an_external_diff_in_global_config_cannot_hide_content(self):
        (self.home / ".gitconfig").write_text('[diff "hide"]\n\ttextconv = echo redacted #\n[diff]\n\texternal = echo nothing-to-see #\n')
        self.stage(".gitattributes", "*.dat diff=hide\n")
        self.stage("x.dat", "this names fooco\n")
        done = self.guard("pre-commit")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertRegex(done.stderr, r"(?m)^  x\.dat:1: term 1$")

    @pruned
    def test_a_global_color_setting_and_diff_algorithm_do_not_change_the_result(self):
        (self.home / ".gitconfig").write_text("[color]\n\tui = always\n[diff]\n\talgorithm = patience\n\tcolorMoved = zebra\n")
        self.stage("notes.txt", "names fooco\n")
        done = self.guard("pre-commit")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertRegex(done.stderr, r"(?m)^  notes\.txt:1: term 1$")

    def test_usage_errors_are_64(self):
        self.assertEqual(self.guard().returncode, 64)
        self.assertEqual(self.guard("pre-merge").returncode, 64)
        self.assertEqual(self.guard("--help").returncode, 0)


class PrePush(Base):
    REMOTE = "local"

    def commit(self, name, text, message="change"):
        (self.repo / name).write_text(text)
        self.git("add", name)
        self.git("commit", "-q", "-m", message, "--no-verify")
        return self.git("rev-parse", "HEAD").stdout.strip()

    def push_line(self, local, remote_sha=ZERO, ref="refs/heads/feature", remote_ref=None):
        return "%s %s %s %s\n" % (ref, local, remote_ref or ref, remote_sha)

    @pruned
    def test_a_new_branch_checks_only_its_own_commits_not_what_the_remote_has(self):
        self.git("checkout", "-q", "-b", "feature")
        tip = self.commit("clean.txt", "a quiet sentence\n")
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip), env={"FAKE_CLAUDE": "clean"})
        self.assertEqual(done.returncode, 0, done.stderr)
        sent = (self.fake / "stdin.txt").read_text()
        self.assertIn("clean.txt", sent)
        self.assertNotIn("README", sent)
        self.assertEqual(self.log()[-1]["mode"], "pre-push")

    @pruned
    def test_a_new_branch_with_a_leak_in_its_first_of_two_commits_blocks(self):
        self.git("checkout", "-q", "-b", "feature")
        self.commit("one.txt", "mentions fooco\n")
        tip = self.commit("two.txt", "clean\n")
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("one.txt:1: term 1", done.stderr)

    @pruned
    def test_an_existing_branch_checks_remote_to_local_and_not_older_commits(self):
        self.git("checkout", "-q", "-b", "feature")
        old = self.commit("old.txt", "old text that names fooco\n")      # already on the remote, so never rechecked
        self.git("push", "-q", "origin", "feature", "--no-verify")
        tip = self.commit("new.txt", "new quiet text\n")
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip, old), env={"FAKE_CLAUDE": "clean"})
        self.assertEqual(done.returncode, 0, done.stderr)
        sent = (self.fake / "stdin.txt").read_text()
        self.assertIn("new.txt", sent)
        self.assertNotIn("old.txt", sent)

    @pruned
    def test_an_existing_branch_with_a_new_leak_blocks(self):
        self.git("checkout", "-q", "-b", "feature")
        old = self.commit("old.txt", "fine\n")
        self.git("push", "-q", "origin", "feature", "--no-verify")
        tip = self.commit("new.txt", "now it names fooco\n")
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip, old))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("new.txt:1: term 1", done.stderr)

    def test_a_committed_rename_to_a_term_name_blocks_at_pre_push(self):
        self.git("checkout", "-q", "-b", "feature")
        old = self.commit("plain.txt", "harmless\n")
        self.git("push", "-q", "origin", "feature", "--no-verify")
        self.git("mv", "plain.txt", "fooco-renamed.txt")
        self.git("commit", "-q", "-m", "rename", "--no-verify")
        tip = self.git("rev-parse", "HEAD").stdout.strip()
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip, old))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("fooco-renamed.txt:0: term 1", done.stderr)

    def test_a_new_branch_with_no_known_remote_base_is_blocked_not_scanned_from_the_start(self):
        lonely = self.tmp / "lonely"
        lonely.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(lonely)], check=True)
        other = self.tmp / "other.git"
        subprocess.run(["git", "init", "-q", "--bare", str(other)], check=True)
        self.git("remote", "add", "unfetched", str(other))
        self.git("checkout", "-q", "-b", "feature")
        tip = self.commit("clean.txt", "a quiet sentence\n")
        done = self.guard("pre-push", "unfetched", str(other), stdin=self.push_line(tip))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("no tracking refs for unfetched: run `git fetch unfetched`, then push again", done.stderr)
        self.assertEqual(self.calls(), 0)

    @pruned
    def test_a_new_branch_is_checked_for_what_the_tracking_refs_lack_and_nothing_else(self):
        self.git("remote", "set-head", "origin", "main")
        self.git("checkout", "-q", "-b", "feature")
        self.commit("one.txt", "first\n")
        tip = self.commit("two.txt", "second\n")
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip), env={"FAKE_CLAUDE": "clean"})
        self.assertEqual(done.returncode, 0, done.stderr)
        sent = (self.fake / "stdin.txt").read_text()
        self.assertIn("one.txt", sent)
        self.assertIn("two.txt", sent)
        self.assertNotIn("README", sent)

    @pruned
    def test_the_remote_ref_name_is_checked_not_only_the_local_one(self):
        self.git("checkout", "-q", "-b", "feature")
        tip = self.commit("clean.txt", "a quiet sentence\n")
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip, ref="refs/heads/main", remote_ref="refs/heads/fooco-branch"))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("refs/heads/fooco-branch:0: term 1", done.stderr)

    @pruned
    def test_a_term_added_in_one_commit_and_removed_in_the_next_is_still_caught(self):
        self.git("checkout", "-q", "-b", "feature")
        self.commit("notes.txt", "keep\nthis names fooco\n", message="add")
        tip = self.commit("notes.txt", "keep\n", message="remove it again")
        net = self.git("diff", "main", tip).stdout
        self.assertNotIn("fooco", net, "the net diff is clean: only the history holds the term")
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("notes.txt:2: term 1", done.stderr)
        self.assertIn("[commit ", done.stderr)

    @pruned
    def test_a_file_added_and_deleted_across_commits_is_checked_for_its_name_and_content(self):
        self.git("checkout", "-q", "-b", "feature")
        self.commit("temp.txt", "quiet\n", message="add")
        self.git("rm", "-q", "temp.txt")
        self.git("commit", "-q", "-m", "delete", "--no-verify")
        tip = self.git("rev-parse", "HEAD").stdout.strip()
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip), env={"FAKE_CLAUDE": "clean"})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("temp.txt", (self.fake / "stdin.txt").read_text(), "the net diff is empty, yet the history's file is sent")

    @pruned
    def test_layer_2_is_given_every_commits_patch_not_only_the_net_diff(self):
        self.git("checkout", "-q", "-b", "feature")
        self.commit("notes.txt", "keep\na subtle sentence added then removed\n", message="add")
        tip = self.commit("notes.txt", "keep\n", message="remove")
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip), env={"FAKE_CLAUDE": "leak"})
        self.assertEqual(done.returncode, 1, done.stderr)
        sent = (self.fake / "stdin.txt").read_text()
        self.assertIn("a subtle sentence added then removed", sent)

    # --- the selection design: one rev-list, one diff-tree

    def sent(self):
        return (self.fake / "stdin.txt").read_text()

    @pruned
    def test_content_already_on_another_remote_branch_is_not_sent(self):
        self.git("checkout", "-q", "-b", "other")
        self.commit("already-public.txt", "a line another branch already published\n")
        self.git("push", "-q", "origin", "other", "--no-verify")
        self.git("checkout", "-q", "-b", "feature")
        tip = self.commit("fresh.txt", "a brand new line\n")
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip), env={"FAKE_CLAUDE": "clean"})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("a brand new line", self.sent())
        self.assertNotIn("already published", self.sent())
        self.assertEqual(self.calls(), 1)

    def merge_fixture(self):
        """main and two branches that conflict on one file; both parents are already on the remote."""
        for name, text in (("left", "left side\n"), ("right", "right side\n")):
            self.git("checkout", "-q", "-b", name, "main")
            self.commit("shared.txt", text, message=name)
            self.git("push", "-q", "origin", name, "--no-verify")
        self.git("checkout", "-q", "left")
        self.git("merge", "-q", "right", check=False)            # conflicts on shared.txt

    def finish_merge(self, resolution, extra_file=None):
        (self.repo / "shared.txt").write_text(resolution)
        self.git("add", "shared.txt")
        if extra_file:
            (self.repo / extra_file[0]).write_text(extra_file[1])
            self.git("add", extra_file[0])
        self.git("commit", "-q", "-m", "merge", "--no-verify")
        return self.git("rev-parse", "HEAD").stdout.strip()

    @pruned
    def test_a_merges_own_resolution_is_caught_and_its_parents_content_is_not_sent(self):
        self.merge_fixture()
        tip = self.finish_merge("resolved with fooco in it\n")
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip, ref="refs/heads/left"))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("shared.txt:1: term 1", done.stderr)

    @pruned
    def test_a_clean_merge_resolution_passes_and_only_its_own_line_is_sent(self):
        self.merge_fixture()
        tip = self.finish_merge("a clean resolved line\n")
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip, ref="refs/heads/left"), env={"FAKE_CLAUDE": "clean"})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("a clean resolved line", self.sent())
        self.assertNotIn("left side", self.sent())
        self.assertNotIn("right side", self.sent())

    @pruned
    def test_a_path_only_the_merge_adds_is_caught(self):
        self.merge_fixture()
        tip = self.finish_merge("resolved\n", extra_file=("fooco-added-in-merge.txt", "quiet\n"))
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip, ref="refs/heads/left"))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("fooco-added-in-merge.txt", done.stderr)

    @pruned
    def test_an_octopus_merges_own_added_line_is_kept_and_checked(self):
        for name in ("one", "two", "three"):
            self.git("checkout", "-q", "-b", name, "main")
            self.commit("%s.txt" % name, "%s\n" % name, message=name)
            self.git("push", "-q", "origin", name, "--no-verify")
        self.git("checkout", "-q", "one")
        self.git("merge", "-q", "--no-commit", "two", "three")
        (self.repo / "extra.txt").write_text("an octopus extra line naming fooco\n")
        self.git("add", "extra.txt")
        self.git("commit", "-q", "-m", "octopus", "--no-verify")
        tip = self.git("rev-parse", "HEAD").stdout.strip()
        self.assertEqual(len(self.git("rev-list", "--parents", "-n", "1", tip).stdout.split()) - 1, 3)
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip, ref="refs/heads/one"))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("extra.txt:1: term 1", done.stderr)

    @pruned
    def test_a_merged_signed_tags_mergetag_header_is_checked(self):
        """git records a `mergetag` header (the merged tag's name, tagger and message) when a SIGNED tag is merged; this builds such a merge commit by hand."""
        self.git("checkout", "-q", "-b", "side", "main")
        side = self.commit("side.txt", "side\n", message="side")
        self.git("checkout", "-q", "-b", "feature", "main")
        feature = self.commit("feature.txt", "feature\n", message="feature")
        tree = self.git("rev-parse", "HEAD^{tree}").stdout.strip()
        raw = ("tree %s\nparent %s\nparent %s\nauthor t <t@t> 1700000000 +0000\ncommitter t <t@t> 1700000000 +0000\n"
               "mergetag object %s\n type commit\n tag v-side\n tagger T <t@t> 1700000000 +0000\n \n tag text that names fooco\n\nmerge the tag\n"
               % (tree, feature, side, side))
        made = subprocess.run(["git", "-C", str(self.repo), "hash-object", "-t", "commit", "-w", "--stdin"], input=raw, capture_output=True, text=True, check=True)
        tip = made.stdout.strip()
        self.assertIn("mergetag", self.git("cat-file", "-p", tip).stdout)
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("COMMIT-HEADER", done.stderr)
        self.assertIn("term 1", done.stderr)

    @pruned
    def test_an_empty_commit_with_a_term_in_its_message_is_blocked_at_pre_push(self):
        self.git("checkout", "-q", "-b", "feature")
        self.git("commit", "-q", "--allow-empty", "-m", "an empty commit that names fooco", "--no-verify")
        tip = self.git("rev-parse", "HEAD").stdout.strip()
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("COMMIT-MESSAGE:1: term 1", done.stderr)

    @pruned
    def test_an_empty_commit_with_a_term_in_its_author_is_blocked_at_pre_push(self):
        self.git("checkout", "-q", "-b", "feature")
        env = {**os.environ, "HOME": str(self.home), "GIT_AUTHOR_NAME": "Someone", "GIT_AUTHOR_EMAIL": "someone@fooco.example", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "--allow-empty", "-m", "nothing to see", "--no-verify"], check=True, env=env, capture_output=True)
        tip = self.git("rev-parse", "HEAD").stdout.strip()
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("COMMIT-HEADER", done.stderr)

    @pruned
    def test_a_clean_empty_commit_passes_and_its_message_is_sent_to_claude(self):
        self.git("checkout", "-q", "-b", "feature")
        self.git("commit", "-q", "--allow-empty", "-m", "a quiet empty commit message", "--no-verify")
        tip = self.git("rev-parse", "HEAD").stdout.strip()
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip), env={"FAKE_CLAUDE": "clean"})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("a quiet empty commit message", self.sent())

    @pruned
    def test_a_remote_sha_notice_is_logged_as_a_code_not_only_printed(self):
        self.git("checkout", "-q", "-b", "feature")
        tip = self.commit("new.txt", "a quiet line\n")
        self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip, "a" * 40), env={"FAKE_CLAUDE": "clean"})
        rec = self.log()[-1]
        self.assertEqual(rec["notes"], ["remote_sha_unknown"])
        self.assertNotIn("a" * 40, json.dumps(rec))

    def test_the_log_reason_never_holds_a_path_a_ref_or_claudes_words(self):
        self.git("checkout", "-q", "-b", "feature")
        self.commit("clean.txt", "quiet\n")
        tree = self.git("rev-parse", "HEAD^{tree}").stdout.strip()
        self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tree, ref="refs/tags/secret-ref-name"))
        (self.repo / "secret-picture-name.bin").write_bytes(b"\x00\x01 binary")
        self.git("add", "secret-picture-name.bin")
        self.guard("pre-commit")
        self.stage("notes.txt", "a quiet sentence\n")
        self.guard("pre-commit", env={"FAKE_CLAUDE": "error"})
        text = (self.home / ".local" / "state" / "leak-guard" / "log.jsonl").read_text()
        for word in ("secret-ref-name", "secret-picture-name", "Not logged in"):
            self.assertNotIn(word, text)
        reasons = [r.get("reason") for r in self.log() if r.get("reason")]
        self.assertTrue(any("peels" in r for r in reasons), reasons)
        self.assertTrue(any("binary" in r for r in reasons), reasons)

    @pruned
    def test_diff_prefix_settings_do_not_confuse_the_pre_push_header_parse(self):
        (self.home / ".gitconfig").write_text("[diff]\n\tnoprefix = true\n")
        self.git("config", "diff.mnemonicPrefix", "true")
        self.git("checkout", "-q", "-b", "feature")
        tip = self.commit("sub-dir-notes.txt", "names fooco here\n")
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertRegex(done.stderr, r"(?m)^  sub-dir-notes\.txt:1: term 1")
        self.assertNotRegex(done.stderr, r"sub-dir-notes\.txt sub-dir-notes\.txt")

    @pruned
    def test_a_replace_ref_that_hides_a_leaky_commit_blocks_the_push(self):
        self.git("checkout", "-q", "-b", "feature")
        clean = self.commit("notes.txt", "a quiet sentence\n", message="clean")
        leaky = self.commit("notes.txt", "this names fooco\n", message="leaky")
        self.git("replace", leaky, clean)
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(leaky), env={"FAKE_CLAUDE": "clean"})
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("replace", done.stderr)

    @pruned
    def test_a_grafts_file_blocks_the_push(self):
        self.git("checkout", "-q", "-b", "feature")
        tip = self.commit("notes.txt", "a quiet sentence\n")
        (self.repo / ".git" / "info").mkdir(exist_ok=True)
        (self.repo / ".git" / "info" / "grafts").write_text("")
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip), env={"FAKE_CLAUDE": "clean"})
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("grafts", done.stderr)

    def test_a_pushurl_that_differs_from_the_url_is_mapped_to_its_remote(self):
        other = self.tmp / "pushto.git"
        subprocess.run(["git", "init", "-q", "--bare", str(other)], check=True)
        self.git("remote", "set-url", "--push", "origin", str(other))
        self.git("checkout", "-q", "-b", "feature")
        tip = self.commit("fresh.txt", "a brand new line\n")
        done = self.guard("pre-push", str(other), str(other), stdin=self.push_line(tip), env={"FAKE_CLAUDE": "clean"})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("a brand new line", self.sent())
        self.assertNotIn("hello", self.sent(), "origin's tracking refs excluded the base commit")

    @pruned
    def test_a_tag_pointing_at_a_tag_is_peeled_and_every_tag_object_is_checked(self):
        self.git("checkout", "-q", "-b", "feature")
        self.commit("clean.txt", "a quiet sentence\n")
        self.git("tag", "-a", "inner", "-m", "inner tag message naming fooco")
        self.git("tag", "-a", "outer", "-m", "a quiet outer message", "inner")
        outer = self.git("rev-parse", "outer").stdout.strip()
        self.assertEqual(self.git("cat-file", "-t", outer).stdout.strip(), "tag")
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(outer, ref="refs/tags/outer"))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("TAG-OBJECT", done.stderr)
        self.assertIn("term 1", done.stderr)

    @pruned
    def test_a_remote_with_no_branches_says_so_and_points_to_the_override(self):
        empty = self.tmp / "empty.git"
        subprocess.run(["git", "init", "-q", "--bare", str(empty)], check=True)
        self.git("remote", "add", "fresh", str(empty))
        self.git("checkout", "-q", "-b", "feature")
        tip = self.commit("fresh.txt", "a brand new line\n")
        done = self.guard("pre-push", "fresh", str(empty), stdin=self.push_line(tip))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("empty", done.stderr)
        self.assertIn("LEAK_GUARD_SKIP", done.stderr)
        self.assertIn("first push", done.stderr)

    @pruned
    def test_author_committer_and_tagger_identities_are_checked(self):
        self.git("checkout", "-q", "-b", "feature")
        (self.repo / "clean.txt").write_text("quiet\n")
        self.git("add", "clean.txt")
        env = {**os.environ, "HOME": str(self.home), "GIT_AUTHOR_NAME": "Someone", "GIT_AUTHOR_EMAIL": "someone@fooco.example", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "-m", "clean", "--no-verify"], check=True, env=env, capture_output=True)
        tip = self.git("rev-parse", "HEAD").stdout.strip()
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("COMMIT-HEADER", done.stderr)
        # a tagger
        self.git("reset", "-q", "--hard", "main")
        self.commit("clean2.txt", "quiet\n")
        env2 = {**os.environ, "HOME": str(self.home), "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "tagger@fooco.example"}
        subprocess.run(["git", "-C", str(self.repo), "tag", "-a", "vt", "-m", "release"], check=True, env=env2, capture_output=True)
        tag = self.git("rev-parse", "vt").stdout.strip()
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tag, ref="refs/tags/vt"))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("TAG-OBJECT", done.stderr)

    @pruned
    def test_a_hundred_rewrites_of_one_file_are_one_call_with_a_small_corpus(self):
        self.git("checkout", "-q", "-b", "feature")
        for i in range(100):
            tip = self.commit("churn.txt", "line a\nline b\n" if i % 2 else "line b\nline a\n", message="rewrite %d" % i)
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip), env={"FAKE_CLAUDE": "clean"})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.calls(), 1)
        self.assertEqual(self.sent().count("line a"), 1)
        self.assertEqual(self.sent().count("line b"), 1)
        self.assertEqual(self.log()[-1]["chunks"], 1)

    def big_branch(self, files=4, lines=4500):
        """Unique content past one chunk (180 KB), with a marker that lands in the second chunk."""
        # The chunks are judged in threads, and the in-process children (tests/support/inproc.py) are not thread-safe: the fake judge runs as a process.
        patcher = mock.patch.dict(os.environ, {"INPROC_CHILDREN": "0"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.git("checkout", "-q", "-b", "feature")
        for f in range(files):
            body = "".join("unique line %d of file %d, long enough to take up room in the chunk\n" % (i, f) for i in range(lines))
            if f == files - 1:
                body += "CHUNK2-MARKER\n"
            tip = self.commit("big%d.txt" % f, body, message="big %d" % f)
        return tip

    @pruned
    def test_a_corpus_over_the_chunk_size_is_split_and_a_leak_in_chunk_two_blocks(self):
        tip = self.big_branch()
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip), env={"FAKE_CLAUDE": "marker"})
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertGreaterEqual(self.calls(), 2)
        self.assertIn("in this chunk", done.stderr)
        self.assertGreaterEqual(self.log()[-1]["chunks"], 2)

    def test_every_chunk_must_pass_and_each_chunk_stays_under_the_cap(self):
        tip = self.big_branch()
        sizes = []
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip), env={"FAKE_CLAUDE": "clean"})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertGreaterEqual(self.calls(), 2)
        self.assertLess(len((self.fake / "stdin.txt").read_bytes()), 200_000)
        self.assertGreaterEqual(self.log()[-1]["chunks"], 2)

    @pruned
    def test_a_chunk_that_fails_closed_blocks_the_whole_push(self):
        tip = self.big_branch()
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip), env={"FAKE_CLAUDE": "exit1"})
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("layer 2", done.stderr)

    def test_twenty_chunks_are_judged_in_parallel_through_the_script(self):
        # Outside-in: the guard runs as a process and its layer 2 runs claude as a process that sleeps 0.5 s a call. With 4 workers the 20
        # chunks take five waves, so the layer-2 wall time is well under the sum of the call times.
        slow = self.tmp / "claude-clean.py"
        slow.write_text(FAKE_CLAUDE)
        slow.chmod(0o755)
        # real-clock: compare overlapping calls with the sum of their real durations
        (self.bin / "claude").write_text('#!/bin/sh\nsleep 0.5\nexec "%s" "$@"\n' % slow)
        tip = self.big_branch(files=1, lines=50_000)
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip),
                          env={"FAKE_CLAUDE": "clean", "LEAK_GUARD_L2_WORKERS": "4"})
        self.assertEqual(done.returncode, 0, done.stderr)
        entry = self.log()[-1]
        print("outside-in: chunks=%s wall_s=%s claude_s=%s (4 workers, 0.5 s a call)" % (entry.get("chunks"), entry.get("wall_s"), entry.get("claude_s")),
              file=sys.stderr)
        self.assertEqual(entry["chunks"], 20)
        self.assertEqual(self.calls(), 20)
        self.assertLess(entry["wall_s"], entry["claude_s"] / 2, entry)

    def test_a_single_line_bigger_than_a_chunk_blocks(self):
        self.git("checkout", "-q", "-b", "feature")
        tip = self.commit("huge.txt", "x" * 200_000 + "\n")
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("one line", done.stderr)
        self.assertEqual(self.calls(), 0)

    @pruned
    def test_a_tag_or_ref_that_peels_to_a_tree_or_blob_blocks(self):
        self.git("checkout", "-q", "-b", "feature")
        self.commit("clean.txt", "quiet\n")
        tree = self.git("rev-parse", "HEAD^{tree}").stdout.strip()
        blob = self.git("rev-parse", "HEAD:clean.txt").stdout.strip()
        for sha, what in ((tree, "tree"), (blob, "blob")):
            done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(sha, ref="refs/tags/odd"))
            self.assertEqual(done.returncode, 1, (what, done.stderr))
            self.assertIn("peels to a %s" % what, done.stderr)
        self.git("tag", "-a", "annotated-tree", "-m", "tag of a tree", tree)
        tag = self.git("rev-parse", "annotated-tree").stdout.strip()
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tag, ref="refs/tags/annotated-tree"))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("peels to a tree", done.stderr)

    @pruned
    def test_a_binary_file_in_a_pushed_commit_blocks_and_names_the_path(self):
        self.git("checkout", "-q", "-b", "feature")
        (self.repo / "picture.bin").write_bytes(b"\x00\x01\x02 binary")
        self.git("add", "picture.bin")
        self.git("commit", "-q", "-m", "binary", "--no-verify")
        tip = self.git("rev-parse", "HEAD").stdout.strip()
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("binary", done.stderr)
        self.assertIn("picture.bin", done.stderr)

    def test_a_remote_sha_missing_locally_gives_a_notice_and_the_push_is_still_checked(self):
        self.git("checkout", "-q", "-b", "feature")
        tip = self.commit("new.txt", "this names fooco\n")
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip, "a" * 40))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("remote sha unknown", done.stderr)
        self.assertIn("run git fetch", done.stderr)
        self.assertIn("new.txt:1: term 1", done.stderr)

    def test_a_push_to_a_url_is_mapped_to_its_remote_and_uses_that_remotes_tracking_refs(self):
        self.git("checkout", "-q", "-b", "feature")
        tip = self.commit("fresh.txt", "a brand new line\n")
        done = self.guard("pre-push", str(self.remote), str(self.remote), stdin=self.push_line(tip), env={"FAKE_CLAUDE": "clean"})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("a brand new line", self.sent())
        self.assertNotIn("README", self.sent())
        self.assertNotIn("hello", self.sent())

    def test_a_push_to_a_url_that_matches_no_remote_is_blocked_with_the_fetch_hint(self):
        self.git("checkout", "-q", "-b", "feature")
        tip = self.commit("fresh.txt", "a brand new line\n")
        done = self.guard("pre-push", "/nowhere/else.git", "/nowhere/else.git", stdin=self.push_line(tip))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("matches no configured remote", done.stderr)
        self.assertEqual(self.calls(), 0)

    @pruned
    def test_the_local_ref_name_is_not_checked_because_it_never_becomes_public(self):
        self.git("checkout", "-q", "-b", "feature")
        tip = self.commit("clean.txt", "a quiet sentence\n")
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip, ref="refs/heads/fooco-local", remote_ref="refs/heads/clean-name"), env={"FAKE_CLAUDE": "clean"})
        self.assertEqual(done.returncode, 0, done.stderr)

    @pruned
    def test_a_lightweight_tag_on_a_commit_enumerates_its_commits(self):
        self.git("checkout", "-q", "-b", "feature")
        tip = self.commit("clean.txt", "a tagged quiet sentence\n")
        self.git("tag", "light")
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip, ref="refs/tags/light"), env={"FAKE_CLAUDE": "clean"})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("a tagged quiet sentence", self.sent())

    def test_a_delete_only_push_makes_no_call_and_a_mixed_push_checks_the_rest(self):
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(ZERO, "a" * 40, ref="refs/heads/gone"))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.calls(), 0)

    @pruned
    def test_branch_and_tag_names_are_checked(self):
        self.git("checkout", "-q", "-b", "feature")
        tip = self.commit("clean.txt", "a quiet sentence\n")
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip, ref="refs/heads/fooco-branch"))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("refs/heads/fooco-branch:0: term 1", done.stderr)
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip, ref="refs/tags/v1-fooco"))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("refs/tags/v1-fooco:0: term 1", done.stderr)

    def test_an_annotated_tag_message_is_checked(self):
        self.git("checkout", "-q", "-b", "feature")
        self.commit("clean.txt", "a quiet sentence\n")
        self.git("tag", "-a", "v1", "-m", "release notes for fooco")
        tag = self.git("rev-parse", "v1").stdout.strip()
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tag, ref="refs/tags/v1"))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("TAG-OBJECT:", done.stderr)
        self.assertIn("term 1", done.stderr)

    def test_a_leak_in_a_commit_message_blocks(self):
        self.git("checkout", "-q", "-b", "feature")
        tip = self.commit("clean.txt", "a quiet sentence\n", message="notes for fooco")
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("COMMIT-MESSAGE:1: term 1", done.stderr)

    @pruned
    def test_a_commit_message_is_sent_to_claude_too(self):
        self.git("checkout", "-q", "-b", "feature")
        tip = self.commit("clean.txt", "a quiet sentence\n", message="subject line\n\nbody line")
        self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip), env={"FAKE_CLAUDE": "clean"})
        sent = (self.fake / "stdin.txt").read_text()
        self.assertIn("=== file: COMMIT-MESSAGE", sent)
        self.assertIn("subject line", sent)
        self.assertIn("body line", sent)

    @pruned
    def test_each_pushed_ref_is_checked_and_a_deleted_ref_is_not(self):
        self.git("checkout", "-q", "-b", "one")
        one = self.commit("one.txt", "clean\n")
        self.git("checkout", "-q", "-b", "two", "main")
        two = self.commit("two.txt", "this names fooco\n")
        lines = self.push_line(one, ref="refs/heads/one") + self.push_line(two, ref="refs/heads/two") + self.push_line(ZERO, "a" * 40, ref="refs/heads/gone")
        done = self.guard("pre-push", "origin", str(self.remote), stdin=lines)
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("two.txt:1: term 1", done.stderr)
        only_delete = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(ZERO, "a" * 40, ref="refs/heads/gone"))
        self.assertEqual(only_delete.returncode, 0, only_delete.stderr)

    @pruned
    def test_the_override_works_for_a_push_too(self):
        self.git("checkout", "-q", "-b", "feature")
        tip = self.commit("one.txt", "mentions fooco\n")
        done = self.guard("pre-push", "origin", str(self.remote), stdin=self.push_line(tip), env={"LEAK_GUARD_SKIP": "ask 4: reviewed by hand"})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual((self.log()[-1]["verdict"], self.log()[-1]["mode"]), ("skip", "pre-push"))

    @pruned
    def test_installed_as_the_real_hooks_a_commit_and_a_push_are_guarded_and_no_verify_bypasses(self):
        hooks = self.repo / ".git" / "hooks"
        launcher = self.home / ".local" / "bin"
        launcher.mkdir(parents=True)
        shutil.copy(SCRIPT, launcher / "leak-guard")   # chezmoi gives the deployed script its executable bit
        (launcher / "leak-guard").chmod(0o755)
        for name in ("pre-commit", "commit-msg", "pre-push"):
            (hooks / name).write_text('#!/bin/sh\nexec "$HOME/.local/bin/leak-guard" %s "$@"\n' % name)
            (hooks / name).chmod(0o755)
        self.git("checkout", "-q", "-b", "feature")
        (self.repo / "leak.txt").write_text("fooco\n")
        self.git("add", "leak.txt")
        env = {**os.environ, "HOME": str(self.home), "PATH": "%s:%s" % (self.bin, os.environ["PATH"]), "FAKE": str(self.fake), "FAKE_CLAUDE": "clean",
               "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        env.pop("LEAK_GUARD_SKIP", None)
        env.pop("CLAUDE_CONFIG_DIR", None)   # the hooks run the guard: a host's own settings dir is never the test's
        run = lambda *a: subprocess.run(["git", "-C", str(self.repo), *a], capture_output=True, text=True, env=env)
        blocked = run("commit", "-q", "-m", "leaky")
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("BLOCKED by the terms list", blocked.stderr)
        run("reset", "-q")                      # nothing staged: an empty commit, whose message only commit-msg can see
        empty = run("commit", "-q", "--allow-empty", "-m", "an empty commit naming fooco")
        self.assertNotEqual(empty.returncode, 0)
        self.assertIn("COMMIT-MESSAGE:1: term 1", empty.stderr)
        run("add", "leak.txt")
        bypass = run("commit", "-q", "-m", "leaky", "--no-verify")
        self.assertEqual(bypass.returncode, 0, bypass.stderr)
        push = run("push", "-q", "origin", "feature")
        self.assertNotEqual(push.returncode, 0)
        self.assertIn("BLOCKED by the terms list", push.stderr)
        self.assertEqual(run("ls-remote", "--heads", str(self.remote), "feature").stdout.strip(), "", "nothing reached the remote")
        ok = run("push", "-q", "origin", "feature", "--no-verify")
        self.assertEqual(ok.returncode, 0, ok.stderr)


class NamesTheRepoAlreadyHolds(Base):
    """Layer 2 judges names, and a name the repository already publishes is not a new leak. Halcyon is invented: it is not a layer-1 term, so only layer 2 can object to it.
    The fake judge reports every FAKE_FLAG name it sees, so whether a report blocks is decided by the guard."""
    REMOTE = "https://github.com/fooco-dev/guarded.git"
    DOCS = "The Halcyon tools live here\nand fooco is a pretend term\n"

    def holds(self, name, text):
        """Commit a file to main and publish it: the repository now holds its words."""
        (self.repo / name).write_text(text)
        self.git("add", name)
        self.git("commit", "-q", "-m", "docs", "--no-verify")
        self.git("push", "-q", "origin", "main", "--no-verify")

    def judge(self, *flag, **more):
        return {"FAKE_CLAUDE": "flagnames", "FAKE_FLAG": ",".join(flag), **more}

    def push(self, tip):
        return self.guard("pre-push", "origin", str(self.remote), stdin="refs/heads/feature %s refs/heads/feature %s\n" % (tip, ZERO), env=self.env)

    @pruned
    def test_a_name_the_head_already_holds_is_not_a_leak_and_is_reported_as_skipped(self):
        self.stage("notes.txt", "see the Halcyon docs\n")
        done = self.guard("pre-commit", env=self.judge("Halcyon"))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("skipped, its name is already in the repository: notes.txt:1: Halcyon", done.stderr)
        rec = self.log()[-1]
        self.assertEqual((rec["verdict"], rec["layer"], rec["findings"], rec["known_skipped"]), ("pass", 2, 0, 1))
        self.assertNotIn("Halcyon", (self.home / ".local" / "state" / "leak-guard" / "log.jsonl").read_text())

    @pruned
    def test_a_name_the_head_does_not_hold_still_blocks(self):
        self.stage("notes.txt", "see the Zephyrine docs\n")
        done = self.guard("pre-commit", env=self.judge("Zephyrine"))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("BLOCKED by Claude (layer 2): 1 finding(s)", done.stderr)
        self.assertNotIn("skipped", done.stderr)

    def test_a_name_over_two_lines_blocks_even_when_its_first_line_is_in_the_repository(self):
        # a push sends the added lines without numbers, so a name can span two of them; git grep reads a pattern with a newline as two
        # patterns, so the known-name check must refuse such a name rather than match its first line (Halcyon, which the head holds)
        self.git("checkout", "-q", "-b", "feature")
        (self.repo / "one.txt").write_text("Halcyon\nZephyrine\n")
        self.git("add", "one.txt")
        self.git("commit", "-q", "-m", "add one.txt", "--no-verify")
        self.env = {"FAKE_CLAUDE": "flagnames", "FAKE_REPORT": "Halcyon\nZephyrine"}
        done = self.push(self.git("rev-parse", "HEAD").stdout.strip())
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("BLOCKED by Claude (layer 2)", done.stderr)
        self.assertNotIn("skipped", done.stderr)

    @pruned
    def test_a_known_and_a_new_name_in_one_change_block_on_the_new_one_only(self):
        self.stage("notes.txt", "Halcyon and Zephyrine\n")
        done = self.guard("pre-commit", env=self.judge("Halcyon", "Zephyrine"))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("BLOCKED by Claude (layer 2): 1 finding(s)", done.stderr)
        self.assertIn("skipped, its name is already in the repository: notes.txt:1: Halcyon", done.stderr)
        self.assertEqual(self.log()[-1]["known_skipped"], 1)

    @pruned
    def test_a_name_added_by_this_same_commit_is_new(self):
        self.stage("one.txt", "Zephyrine\n")
        self.stage("notes.txt", "see Zephyrine\n")
        self.assertEqual(self.guard("pre-commit", env=self.judge("Zephyrine")).returncode, 1)

    @pruned
    def test_a_finding_with_no_name_or_a_name_the_change_does_not_hold_blocks(self):
        self.stage("notes.txt", "see the Halcyon docs\n")
        self.assertEqual(self.guard("pre-commit", env=self.judge("Halcyon", FAKE_NONAME="1")).returncode, 1)
        self.assertEqual(self.guard("pre-commit", env={"FAKE_CLAUDE": "flagnames", "FAKE_REPORT": "Halcyon"}).returncode, 0, "control: the change holds Halcyon")
        self.stage("notes.txt", "a quiet sentence\n")
        done = self.guard("pre-commit", env={"FAKE_CLAUDE": "flagnames", "FAKE_REPORT": "Halcyon"})
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertEqual(self.guard("pre-commit", env={"FAKE_CLAUDE": "leak"}).returncode, 1, "a finding with no name field at all")

    @pruned
    def test_a_layer_1_term_the_repository_holds_still_blocks(self):
        self.stage("notes.txt", "fooco again\n")
        done = self.guard("pre-commit", env=self.judge("fooco"))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("BLOCKED by the terms list (layer 1)", done.stderr)
        self.assertEqual(self.calls(), 0)

    @pruned
    def test_text_mode_uses_the_target_repositorys_remote_tracking_refs_as_its_base(self):
        (self.tmp / "body.md").write_text("see the Halcyon docs\n")
        done = self.guard("text", "--repo", "fooco-dev/guarded", str(self.tmp / "body.md"), env=self.judge("Halcyon"))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("skipped, its name is already in the repository", done.stderr)
        self.assertIn("Halcyon", done.stderr)
        self.assertIn("do not report them: Halcyon", (self.fake / "stdin.txt").read_text(),
                      "the prompt names what the target branch already publishes")
        (self.tmp / "other.md").write_text("see the Zephyrine docs\n")
        done = self.guard("text", "--repo", "fooco-dev/guarded", str(self.tmp / "other.md"), env=self.judge("Zephyrine"))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertNotIn("do not report them", (self.fake / "stdin.txt").read_text())

    def test_text_mode_without_the_target_repository_has_no_base(self):
        (self.tmp / "body.md").write_text("see the Halcyon docs\n")
        done = self.guard("text", str(self.tmp / "body.md"), env=self.judge("Halcyon"))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertNotIn("do not report them", (self.fake / "stdin.txt").read_text())

    @pruned
    def test_a_push_skips_a_name_the_remote_already_holds(self):
        self.git("checkout", "-q", "-b", "feature")
        (self.repo / "notes.txt").write_text("see the Halcyon docs\n")
        self.git("add", "notes.txt")
        self.git("commit", "-q", "-m", "mention", "--no-verify")
        tip = self.git("rev-parse", "HEAD").stdout.strip()
        self.env = self.judge("Halcyon")
        done = self.push(tip)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("skipped, its name is already in the repository: notes.txt:1: Halcyon", done.stderr)

    @pruned
    def test_a_push_blocks_a_name_an_earlier_unpushed_commit_added(self):
        self.git("checkout", "-q", "-b", "feature")
        for name, text in (("one.txt", "Zephyrine\n"), ("two.txt", "see Zephyrine\n")):
            (self.repo / name).write_text(text)
            self.git("add", name)
            self.git("commit", "-q", "-m", "add " + name, "--no-verify")
        self.env = self.judge("Zephyrine")
        done = self.push(self.git("rev-parse", "HEAD").stdout.strip())
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("BLOCKED by Claude (layer 2)", done.stderr)

    @pruned
    def test_a_push_does_not_count_a_name_only_in_the_local_checkout(self):
        self.git("checkout", "-q", "-b", "feature")
        (self.repo / "local.txt").write_text("Quillon\n")
        self.git("add", "local.txt")
        self.git("commit", "-q", "-m", "local", "--no-verify")
        self.git("reset", "-q", "--hard", "HEAD~1")        # gone from the branch, and the remote never had it
        (self.repo / "notes.txt").write_text("see Quillon\n")
        self.git("add", "notes.txt")
        self.git("commit", "-q", "-m", "mention", "--no-verify")
        self.env = self.judge("Quillon")
        self.assertEqual(self.push(self.git("rev-parse", "HEAD").stdout.strip()).returncode, 1)


class OverrideApproval(Base):
    """The override must name an approval the agent cannot create alone: LEAK_GUARD_SKIP="ask N: reason", confirmed by the machine's approval checker."""

    def test_an_unformatted_skip_is_refused(self):
        self.stage("notes.txt", "this names fooco\n")
        for value in ("just a reason", "ask 7", "ask 7:", "ask 7:   ", "ask seven: reason", "Ask 7: reason"):
            with self.subTest(value):
                (self.home / ".local" / "state" / "leak-guard" / "used-asks").unlink(missing_ok=True)
                done = self.guard("pre-commit", env={"LEAK_GUARD_SKIP": value})
                self.assertEqual(done.returncode, 1, done.stderr)
                self.assertIn("ask N: reason", done.stderr)
                self.assertEqual(self.calls(), 0)
                rec = self.log()[-1]
                self.assertEqual((rec["verdict"], rec["layer"]), ("block", "override"))

    def test_with_no_checker_every_skip_is_refused(self):
        self.stage("notes.txt", "this names fooco\n")
        (self.home / ".config" / "leak-guard" / "approval-check").unlink()
        done = self.guard("pre-commit", env={"LEAK_GUARD_SKIP": "ask 7: reason"})
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("no approval checker on this machine", done.stderr)
        self.assertEqual(self.calls(), 0)
        self.assertEqual(self.log()[-1]["verdict"], "block")

    def test_a_checker_that_says_no_is_refused_with_its_stderr_shown(self):
        self.stage("notes.txt", "this names fooco\n")
        done = self.guard("pre-commit", env={"LEAK_GUARD_SKIP": "ask 7: reason", "FAKE_CHECKER": "refuse"})
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("the checker says no", done.stderr)
        self.assertIn("ask 7", done.stderr)
        rec = self.log()[-1]
        self.assertEqual((rec["verdict"], rec["layer"]), ("block", "override"))

    @pruned
    def test_an_approval_lets_the_skip_through_once_and_is_logged_with_its_ask(self):
        self.stage("notes.txt", "this names fooco\n")
        done = self.guard("pre-commit", env={"LEAK_GUARD_SKIP": "ask 7: a reason for the record"})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.calls(), 0)
        rec = self.log()[-1]
        self.assertEqual((rec["verdict"], rec["layer"], rec["ask"]), ("skip", "override", 7))
        self.assertNotIn("reason", rec)
        raw = (self.home / ".local" / "state" / "leak-guard" / "log.jsonl").read_text()
        self.assertNotIn("a reason for the record", raw)
        self.assertEqual(json.loads((self.fake / "checker-args.json").read_text()), ["7"])      # the checker got the ask id, and nothing else
        used = self.home / ".local" / "state" / "leak-guard" / "used-asks"
        self.assertEqual(stat.S_IMODE(used.stat().st_mode), 0o600)

    def test_an_unrunnable_or_empty_or_unreadable_checker_refuses(self):
        self.stage("notes.txt", "this names fooco\n")
        ac = self.home / ".config" / "leak-guard" / "approval-check"
        for content, text in (("/no/such/checker-anywhere\n", "cannot run the approval checker"), ("\n", "holds no command"),
                              ('say "unbalanced\n', "not a readable command line")):
            with self.subTest(content.strip() or "empty"):
                ac.write_text(content)
                done = self.guard("pre-commit", env={"LEAK_GUARD_SKIP": "ask 7: reason"})
                self.assertEqual(done.returncode, 1, done.stderr)
                self.assertIn(text, done.stderr)
                self.assertNotIn("Traceback", done.stderr)
                self.assertEqual(self.log()[-1]["verdict"], "block")

    @pruned
    def test_the_same_ask_a_second_time_is_refused_and_a_new_ask_works(self):
        self.stage("notes.txt", "this names fooco\n")
        self.assertEqual(self.guard("pre-commit", env={"LEAK_GUARD_SKIP": "ask 7: first"}).returncode, 0)
        self.stage("more.txt", "also names fooco\n")
        again = self.guard("pre-commit", env={"LEAK_GUARD_SKIP": "ask 7: second"})
        self.assertEqual(again.returncode, 1, again.stderr)
        self.assertIn("already used", again.stderr)
        self.assertEqual(self.guard("pre-commit", env={"LEAK_GUARD_SKIP": "ask 8: fresh"}).returncode, 0)

    def bare_remote(self):
        remote = self.tmp / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
        self.git("remote", "add", "origin", str(remote))
        self.git("push", "-q", "origin", "main", "--no-verify")
        return remote

    @pruned
    def test_one_ask_cannot_pass_pre_commit_and_then_pre_push(self):
        remote = self.bare_remote()
        self.stage("notes.txt", "this names fooco\n")
        self.assertEqual(self.guard("pre-commit", env={"LEAK_GUARD_SKIP": "ask 7: by hand"}).returncode, 0)
        done = self.guard("pre-push", "origin", str(remote), stdin="", env={"LEAK_GUARD_SKIP": "ask 7: by hand"})
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("already used", done.stderr)
        self.assertIn("pre-commit", done.stderr)      # the refusal names what the ask was spent on

    @pruned
    def test_an_ask_is_single_use_in_text_and_in_pre_push(self):
        body = self.tmp / "body.txt"
        body.write_text("fooco\n")
        self.assertEqual(self.guard("text", str(body), env={"LEAK_GUARD_SKIP": "ask 7: r"}).returncode, 0)
        remote = self.bare_remote()
        spent = self.guard("pre-push", "origin", str(remote), stdin="", env={"LEAK_GUARD_SKIP": "ask 7: r"})
        self.assertEqual(spent.returncode, 1, spent.stderr)
        self.assertIn("already used", spent.stderr)
        self.assertEqual(self.guard("pre-push", "origin", str(remote), stdin="", env={"LEAK_GUARD_SKIP": "ask 8: r"}).returncode, 0)
        again = self.guard("pre-push", "origin", str(remote), stdin="", env={"LEAK_GUARD_SKIP": "ask 8: r"})
        self.assertEqual(again.returncode, 1, again.stderr)
        self.assertIn("already used", again.stderr)

    @pruned
    def test_pre_commit_then_commit_msg_on_the_same_tree_passes_and_spends_the_ask(self):
        self.stage("notes.txt", "this names fooco\n")
        self.assertEqual(self.guard("pre-commit", env={"LEAK_GUARD_SKIP": "ask 9: by hand"}).returncode, 0)
        self.assertEqual(self.guard("commit-msg", self.message_file("fooco\n"), env={"LEAK_GUARD_SKIP": "ask 9: by hand"}).returncode, 0)
        records = (self.home / ".local" / "state" / "leak-guard" / "used-asks").read_text().splitlines()
        self.assertEqual(len(records), 2)
        for record, mode in zip(records, ("pre-commit", "commit-msg")):
            self.assertRegex(record, r"^9 %s [0-9a-f]{40}$" % mode)      # each use records the mode and the index tree
        spent = self.guard("text", str(self.spent_file()), env={"LEAK_GUARD_SKIP": "ask 9: by hand"})
        self.assertEqual(spent.returncode, 1, spent.stderr)
        self.assertIn("already used", spent.stderr)

    def spent_file(self):
        path = self.tmp / "spent.txt"
        path.write_text("fooco\n")
        return str(path)

    @pruned
    def test_commit_msg_alone_with_an_unused_ask_passes_once(self):
        self.assertEqual(self.guard("commit-msg", self.message_file("fooco\n"), env={"LEAK_GUARD_SKIP": "ask 7: by hand"}).returncode, 0)
        again = self.guard("commit-msg", self.message_file("fooco\n"), env={"LEAK_GUARD_SKIP": "ask 7: by hand"})
        self.assertEqual(again.returncode, 1, again.stderr)
        self.assertIn("already used", again.stderr)
        spent = self.guard("text", str(self.spent_file()), env={"LEAK_GUARD_SKIP": "ask 7: by hand"})
        self.assertEqual(spent.returncode, 1, spent.stderr)
        self.assertIn("already used", spent.stderr)

    @pruned
    def test_commit_msg_after_pre_commit_on_a_different_tree_is_refused(self):
        self.stage("notes.txt", "this names fooco\n")
        self.assertEqual(self.guard("pre-commit", env={"LEAK_GUARD_SKIP": "ask 7: by hand"}).returncode, 0)
        self.stage("more.txt", "also names fooco\n")      # the index tree changes between the two hooks
        done = self.guard("commit-msg", self.message_file("fooco\n"), env={"LEAK_GUARD_SKIP": "ask 7: by hand"})
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("already used", done.stderr)

    def test_two_concurrent_uses_only_one_passes(self):
        """Both uses are approved and arrive at the used-asks step together (a barrier holds them there): the read-check-append must be atomic."""
        mod = load_guard()
        saved = {k: os.environ[k] for k in ("LEAK_GUARD_CONFIG_DIR", "XDG_STATE_HOME") if k in os.environ}
        os.environ.update(LEAK_GUARD_CONFIG_DIR=str(self.home / ".config" / "leak-guard"), XDG_STATE_HOME=str(self.home / ".local" / "state"))
        self.addCleanup(lambda: [os.environ.pop(k, None) for k in ("LEAK_GUARD_CONFIG_DIR", "XDG_STATE_HOME")])
        self.addCleanup(os.environ.update, saved)
        barrier = threading.Barrier(2, timeout=30)
        def synced_run(cmd, **kw):      # the checker approves, then both uses wait for each other before the used-asks step
            barrier.wait()
            return subprocess.CompletedProcess(cmd, 0, b"", b"")
        patcher = mock.patch.object(mod.subprocess, "run", synced_run)      # one patch for both threads, stopped once
        patcher.start()
        self.addCleanup(patcher.stop)
        results = []
        def use():
            try:
                results.append(mod.approve_skip("ask 7: by hand", "text"))
            except mod.Block as b:
                results.append(b)
        threads = [threading.Thread(target=use) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        passed = [r for r in results if not isinstance(r, mod.Block)]
        self.assertEqual(len(passed), 1, results)
        records = (self.home / ".local" / "state" / "leak-guard" / "used-asks").read_text().splitlines()
        self.assertEqual(records, ["7 text"])


def _part(text):
    """The part number a made-up prompt or data carries as its PART-<k> marker."""
    return int(text.split("PART-", 1)[1].split("\n", 1)[0])


class ParallelJudge(Base):
    """run()'s layer 2 for one push of 20 made-up parts, in this process. judge_parts runs them in a pool and the walk reports them in part order.
    The fakes read each part's number from its PART-<k> marker and answer, wait, fail or raise as the test says. No test waits on the clock:
    a test waits on an event that another part's judge call sets, and each such wait has a name, so a timeout says which one it was."""
    REMOTE = "local"
    PARTS = 20
    SPEED_WORKERS = "8"     # the speed test's pool size; a red control runs it at "1"
    WAIT_S = 30             # the longest a named wait may block; past it the wait is recorded in self.timeouts and the test fails

    CASES = {
        "all pass": {},
        "one leak in the middle": {10: "leak"},
        "two leaks": {5: "leak", 12: "leak"},
        "one bad JSON": {9: "badjson"},
        "one timeout": {14: "timeout"},
        "spend limit, then pi passes": {4: "spend"},
        "spend limit, then pi fails": {6: "spendfail"},
        "split raises above the first leak": {3: "leak", 11: "splitraise"},
    }

    def setUp(self):
        super().setUp()
        self.answers, self.called = {}, []
        # on_call[k] runs inside part k's fake judge call; hold[i] runs before part i's skip check; trigger[k] is an event that part k's call must
        # see set (trigger_seen[k] records whether it was); done[k] is set once part k's worker has returned, after block_at has run for it
        self.on_call, self.hold, self.trigger, self.trigger_seen = {}, {}, {}, {}
        self.done = {k: threading.Event() for k in range(1, self.PARTS + 1)}
        self.timeouts = []      # the names of named waits that timed out
        self.tls = threading.local()
        self.mod = load_guard()
        old = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, old)
        self.git("checkout", "-q", "-b", "feature")
        (self.repo / "change.txt").write_text("made-up text for the layer 2 test\n")
        self.git("add", "change.txt")
        self.git("commit", "-q", "-m", "change", "--no-verify")
        self.tip = self.git("rev-parse", "HEAD").stdout.strip()

    def push_line(self, local):
        return "refs/heads/feature %s refs/heads/feature %s\n" % (local, ZERO)

    def fake_chunks(self, context, items, limit, intro=None):
        return [("PART-%d\n" % k, "PART-%d\n" % k) for k in range(1, self.PARTS + 1)]

    def wait(self, event, what):
        """Block until `event` is set, for at most WAIT_S seconds. One named wait, not a loop: a timeout is recorded by name, then raised."""
        if not event.wait(self.WAIT_S):
            self.timeouts.append(what)
            raise AssertionError(what)

    def fake_claude(self, prompt):
        k = _part(prompt)
        self.tls.part = k          # the pool's wrapper reads this: which part's judge call ran in this worker
        self.called.append(k)
        if k in self.trigger:
            self.trigger_seen[k] = self.trigger[k].is_set()   # is the event this part had to wait for already set, when its call runs?
        if k in self.on_call:
            self.on_call[k]()
        how = self.answers.get(k, "clean")
        one = {"claude_s": 0.5, "cost_usd": 0.0, "judge": "claude"}
        if how == "badjson":
            raise self.mod.Block("layer 2", "claude's answer was not the JSON object asked for; treated as a leak", 2)
        if how == "timeout":
            raise self.mod.Block("layer 2", "claude gave no answer in 120 s (timed out)", 2)
        if how in ("spend", "spendfail"):
            raise self.mod.SpendLimit("made-up monthly spend limit", 0.5)
        if how in ("leak", "splitraise"):
            return True, [{"file": "change.txt", "line": 1, "text": "PART-%d" % k, "why": "made up"}], one
        return False, [], one

    def fake_pi(self, prompt, limited):
        if self.answers.get(_part(prompt)) == "spendfail":
            raise self.mod.Block("layer 2", "claude hit its spend limit (made-up); the pi fallback exited 1: made up", 2,
                                 "claude spend limit; pi fallback exited 1")
        return False, [], {"claude_s": limited.claude_s, "pi_s": 0.1, "cost_usd": 0.0, "judge": "pi"}

    def fake_split(self, findings, data, trees):
        if self.answers.get(_part(data)) == "splitraise":
            raise RuntimeError("made-up split failure")
        return findings, []

    def marking_pool(self):
        """The guard's pool class, with submit wrapped: a part's worker is marked done (self.done) once the worker function has returned, so
        after block_at has run for that part. The part is the one its fake judge call saw in its PART-<k> marker, never a submit argument."""
        base, tls, done = self.mod.ThreadPoolExecutor, self.tls, self.done

        class Marking(base):
            def submit(pool, fn, /, *a, **kw):
                def worker():
                    tls.part = None
                    try:
                        return fn(*a, **kw)
                    finally:
                        if tls.part is not None:
                            done[tls.part].set()
                return super().submit(worker)
        return Marking

    def run_push(self, workers):
        """(exit code, stderr, the log fields that must match, the whole log entry) for the push, with LEAK_GUARD_L2_WORKERS set to `workers`."""
        entries, err = [], io.StringIO()
        with contextlib.ExitStack() as stack:
            for name, fake in (("chunk_prompts", self.fake_chunks), ("claude_layer2", self.fake_claude), ("pi_layer2", self.fake_pi),
                               ("split_findings", self.fake_split), ("log", entries.append),
                               ("_l2_before", lambda i: self.hold.get(i, lambda: None)())):
                stack.enter_context(mock.patch.object(self.mod, name, fake))
            stack.enter_context(mock.patch.object(self.mod, "ThreadPoolExecutor", self.marking_pool()))
            stack.enter_context(mock.patch.dict(os.environ, {"HOME": str(self.home)}))
            os.environ.pop("LEAK_GUARD_L2_WORKERS", None)
            if workers is not None:
                os.environ["LEAK_GUARD_L2_WORKERS"] = workers
            stack.enter_context(contextlib.redirect_stderr(err))
            rc = self.mod.run("pre-push", self.push_line(self.tip).splitlines(), "origin", str(self.remote))
        entry = entries[-1] if entries else {}
        keep = {k: entry.get(k) for k in ("verdict", "layer", "findings", "reason", "claude_s", "judge", "chunks", "known_skipped")}
        return rc, err.getvalue(), keep, entry

    def test_one_worker_and_eight_give_the_same_exit_code_text_and_log_for_eight_cases(self):
        differences = []
        for name, answers in self.CASES.items():
            with self.subTest(case=name):
                self.answers, self.called = answers, []
                one = self.run_push("1")
                eight = self.run_push("8")
                if one[:3] != eight[:3]:
                    differences.append((name, one[:3], eight[:3]))
        print("equivalence cases=%d differences=%d" % (len(self.CASES), len(differences)), file=sys.stderr)
        self.assertEqual(differences, [])

    def test_twenty_parts_are_judged_eight_at_a_time(self):
        gather = threading.Barrier(8, timeout=self.WAIT_S)     # the first 8 judge calls to arrive meet here: all 8 must be in flight at once
        lock = threading.Lock()
        state = {"arrived": 0, "inside": 0, "most": 0}

        def rendezvous():
            with lock:
                state["arrived"] += 1
                meets = state["arrived"] <= 8
                state["inside"] += 1
                state["most"] = max(state["most"], state["inside"])
            try:
                if meets:
                    gather.wait()
            except threading.BrokenBarrierError:
                self.timeouts.append("8 judge calls in flight at once (the barrier of 8)")
                raise
            finally:
                with lock:
                    state["inside"] -= 1

        self.on_call = {k: rendezvous for k in range(1, self.PARTS + 1)}
        rc, err, keep, entry = self.run_push(self.SPEED_WORKERS)
        print("speed: wall_s=%s claude_s=%s most_in_flight=%d" % (entry.get("wall_s"), entry.get("claude_s"), state["most"]), file=sys.stderr)
        self.assertEqual(self.timeouts, [])
        self.assertEqual(rc, 0, err)
        self.assertEqual(entry["chunks"], 20)
        self.assertEqual(len(self.called), 20)
        self.assertEqual(state["most"], 8)

    def test_a_part_that_blocks_is_the_one_reported_with_its_part_number(self):
        self.answers = {13: "leak"}
        rc, err, keep, entry = self.run_push("8")
        self.assertEqual(rc, 1, err)
        self.assertIn("part 13 of 20", err)
        self.assertEqual(keep["verdict"], "block")

    def test_a_part_that_fails_closed_blocks_the_push_and_is_not_swallowed(self):
        self.answers = {13: "badjson"}
        rc, err, keep, entry = self.run_push("8")
        self.assertEqual(rc, 1, err)
        self.assertIn("was not the JSON object", err)     # part 13's own error is the one reported
        self.assertNotIn("was not judged", err)           # and no part above it is taken for a pass or a gap
        self.assertEqual(keep["verdict"], "block")

    def test_the_lowest_blocking_part_is_reported_not_the_first_to_finish(self):
        self.answers = {3: "leak", 5: "leak"}
        self.hold = {3: lambda: self.wait(self.done[5], "part 3 held until part 5 is recorded")}   # part 5 blocks first, then part 3 goes on
        self.trigger = {3: self.done[5]}
        rc, err, keep, entry = self.run_push("8")
        self.assertEqual(self.timeouts, [])
        self.assertIs(self.trigger_seen.get(3), True)     # part 3's judge call ran after part 5 was recorded
        self.assertEqual(rc, 1, err)
        self.assertIn("part 3 of 20", err)
        self.assertIn("change.txt:1: PART-3 (made up)", err)     # part 3's own finding is the one reported
        for gone in ("part 5 of 20", "PART-5", "was not judged"):
            self.assertNotIn(gone, err)

    def test_a_part_below_one_that_failed_is_still_judged_and_its_leak_is_reported(self):
        self.answers = {1: "leak", 2: "badjson"}
        self.hold = {1: lambda: self.wait(self.done[2], "part 1 held until part 2 is recorded")}   # part 2 fails first, then part 1 goes on
        self.trigger = {1: self.done[2]}
        rc, err, keep, entry = self.run_push("8")
        self.assertEqual(self.timeouts, [])
        self.assertIs(self.trigger_seen.get(1), True)     # part 1's judge call ran after part 2 failed and was recorded
        self.assertEqual(rc, 1, err)
        self.assertIn("part 1 of 20", err)
        self.assertIn("change.txt:1: PART-1 (made up)", err)     # part 1's own finding is reported, so it was judged
        self.assertNotIn("was not judged", err)

    def test_after_a_part_fails_the_parts_above_it_are_not_sent(self):
        self.answers = {1: "badjson"}
        self.on_call = {2: lambda: self.wait(self.done[1], "part 2 held until part 1 is recorded")}   # part 2 is still in flight when part 1 fails
        rc, err, keep, entry = self.run_push("2")
        self.assertEqual(self.timeouts, [])
        self.assertEqual(rc, 1, err)
        self.assertIn("layer 2", err)
        self.assertIn("was not the JSON object", err)     # part 1's own error is the one reported
        self.assertNotIn("was not judged", err)           # and a part above it is not taken for a gap
        self.assertLessEqual(len(self.called), 2, self.called)
        self.assertFalse([k for k in self.called if k > 2], self.called)

    def test_a_part_with_no_result_blocks_the_push(self):
        real = self.mod.judge_parts

        def with_a_gap(prompts, trees):
            results = real(prompts, trees)
            results[3] = None
            return results
        with mock.patch.object(self.mod, "judge_parts", with_a_gap):
            rc, err, keep, entry = self.run_push("8")
        self.assertEqual(rc, 1, err)
        self.assertIn("part 4 of 20 was not judged", err)

    def test_a_one_part_push_is_judged_as_before_whatever_the_worker_setting(self):
        self.PARTS = 1
        rc, err, keep, entry = self.run_push("abc")     # no pool, so the setting is never read
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.called, [1])

    def test_a_bad_worker_setting_blocks_before_any_part_is_sent(self):
        for raw in ("0", "abc", "9"):
            with self.subTest(setting=raw):
                self.called = []
                rc, err, keep, entry = self.run_push(raw)
                self.assertEqual(rc, 1, err)
                self.assertIn("LEAK_GUARD_L2_WORKERS must be a whole number from 1 to 8", err)
                self.assertEqual(self.called, [])


if __name__ == "__main__":
    unittest.main()
