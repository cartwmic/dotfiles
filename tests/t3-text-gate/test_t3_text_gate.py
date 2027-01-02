"""The check of public text in T3's own pull request and issue tools (hooks/t3_text_gate.py), before a call leaves this machine.

Each case sends one harness's own hook payload to the hook command that harness's installer renders, in a scratch HOME laid out as deployed, with the real
`public-text-check` and class table. Only `gh` is a stand-in. After the first real start per harness (and outside shell-fallback, crash and timeout tests, or
`CI_OLD_SUITE=1`), `Gate.run_hook` runs `t3_text_gate.py` and `public-text-check` in process via `tests/support/inproc.py`. Class Functions calls the functions
directly instead, with small scratch programs where they start `git` or the checker. The keys are made up and put together here, so no scanner sees one in the repository.

    python3 tests/t3-text-gate/test_t3_text_gate.py
"""
import atexit
import contextlib
import importlib
import importlib.util
import io
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import traceback
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/support"))
import bin_render  # noqa: E402
import hooks_render  # noqa: E402
import inproc  # noqa: E402
import old_suite  # noqa: E402
import public_text_table  # noqa: E402
import source_slice  # noqa: E402
import t3_store  # noqa: E402

_GENUINE_POPEN = subprocess.Popen
_REAL_HOOK_RAN = set()  # harnesses whose rendered shell command has already run in a real subprocess in this process
_REAL_CHECKER_RAN = False
_CHECKER_BYTES = (ROOT / "dot_local/bin/executable_public-text-check").read_bytes()
_HOOK_MODULES = ("t3_text_gate", "t3_text_leak", "t3_text_header", "t3_text_other", "vouch_adapter", "guard_deadline", "antigravity_payload", "gh_agent_header", "gh_comment_check")


class _InprocPopen:
    """Result stand-in for t3_text_leak.run_checker's subprocess.Popen call when public-text-check runs in process."""

    def __init__(self, rc, err):
        self.returncode = rc
        self._err = err

    def communicate(self, input=None, timeout=None):
        return None, self._err

HOOKS = hooks_render.hooks_dir("personal")
KEY = "ghp_" + "aB3" * 12
CLEAN = "Say what the change does."
TOOL_FIELDS = {  # the tool, a call that fills every field that carries text, the names of those fields
    "pull_request_create": ({"title": CLEAN, "body": CLEAN}, ["title", "body"]),
    "pull_request_update": ({"number": 5, "title": CLEAN, "body": CLEAN}, ["title", "body"]),
    "pull_request_respond": ({"number": 5, "body": CLEAN}, ["body"]),
    "pull_request_review": ({"verdict": "comment", "body": CLEAN, "comments": [{"path": "a", "line": 1, "body": CLEAN}, {"path": "b", "line": 2, "body": CLEAN}]},
                            ["body", "comments[0].body", "comments[1].body"]),
    "create_issue": ({"title": CLEAN, "body": CLEAN}, ["title", "body"]),
    "comment_on_issue": ({"key": "#5", "body": CLEAN}, ["body"]),
}
NO_TEXT = [("pull_request_update", {"number": 5, "ready": True, "addLabels": ["bug"]}), ("pull_request_respond", {"reviewThreadId": "t", "resolved": True}),
           ("pull_request_review", {"verdict": "approve", "expectedHeadSha": "abc", "comments": []})]
AFTER_CHECKS = "\n# tool: a TEXT_TOOLS name."  # the line of the gate that follows CHECKS
# A stand-in for GitHub: repos/acme/private is private, repos/acme/public is public, anything else is not found. It writes down what it was asked.
FAKE_GH = """#!/bin/sh
echo "$2" >> "$HOME/gh-asked"
case $2 in repos/acme/private) echo true;; repos/acme/public) echo false;; *) exit 1;; esac
"""
# The program class Functions puts where public-text-check belongs. Its first line, which sets home, status and stderr, is added there.
CHECKER = """
import json, os, sys
from pathlib import Path
files = [word.split("=", 1) for flag, word in zip(sys.argv, sys.argv[1:]) if flag == "--file"]
texts = {surface: Path(path).read_bytes().decode() for surface, path in files}
Path(home, "asked.json").write_text(json.dumps({"args": sys.argv[1:], "texts": texts, "paths": [path for _, path in files], "skip": os.environ.get("PUBLIC_TEXT_SKIP")}))
hits = ["  %s:%d: made up" % (surface, n) for surface, text in texts.items() for n, line in enumerate(text.split("\\n"), 1) if "HIT" in line]
sys.stderr.write("\\n".join(["refused:", *hits, ""]) if stderr is None else stderr)
sys.stderr.flush()
if status < 0:
    os.kill(os.getpid(), -status)
sys.exit(status)
"""


def shell_names(harness, tool, args):
    """The ways HARNESS names a T3 tool call, as (tool_name, tool_input)."""
    if harness == "cursor":
        return [("MCP:" + tool, args)] + [("CallDynamicTool", {"namespace": server, "toolName": tool, "arguments": form}) for server in ("t3-code", "t3_code") for form in (args, json.dumps(args))]
    if harness == "antigravity":  # a server T3 hands to the session, that server's wrapper tool, and a server from the settings file
        return [("mcp_t3-code_" + tool, args)] + [call for form in (args, json.dumps(args)) for call in (
            ("mcp_t3-code_tool_call", {"name": tool, "arguments": form}), ("call_mcp_tool", {"ServerName": "t3-code", "ToolName": tool, "Arguments": form}),
            ("call_mcp_tool", {"ServerName": "t3-code", "ToolName": "tool_call", "Arguments": {"name": tool, "arguments": form}}),
            ("call_mcp_tool", {"ServerName": "t3-code", "ToolName": "tool_call", "Arguments": json.dumps({"name": tool, "arguments": form})}))]
    return [("mcp__%s__%s" % ("t3_code" if harness == "codex" else "t3-code", tool), args)]


def payload_of(harness, name, args, cwd):
    """The hook payload, as the harness writes it."""
    if harness == "antigravity":
        return {"hookEventName": "PreToolUse", "toolCall": {"name": name, "args": args}, "cwd": cwd, "lastUserInput": "Use create_issue of t3-code with a \"body\"."}
    return {"tool_name": name, "tool_input": args, "cwd": cwd}


def with_text(args, field, text):
    """A copy of ARGS with the text field named like `comments[1].body` set to TEXT."""
    args = json.loads(json.dumps(args))
    index = re.fullmatch(r"comments\[(\d+)\]\.body", field)
    if index:
        args["comments"][int(index.group(1))]["body"] = text
    else:
        args[field] = text
    return args


def installed(harness):
    """[(matcher, command, timeout)] of the gate, as the harness's personal installer writes it into an empty file."""
    source = {"claude": "dot_claude/modify_settings.json.tmpl", "codex": "dot_codex/modify_hooks.json.tmpl", "cursor": "dot_cursor/modify_hooks.json.tmpl",
              "antigravity": "dot_gemini/config/modify_hooks.json.tmpl"}[harness]
    doc = json.loads(install(source, "{}"))
    hooks = doc["agent-harness-shell-guard"] if harness == "antigravity" else doc["hooks"]
    groups = hooks["preToolUse" if harness == "cursor" else "PreToolUse"]
    return [(g["matcher"], h["command"], h.get("timeout")) for g in groups for h in g.get("hooks", [g]) if "t3_text_gate.py" in h["command"]]


_scripts = {}


def install(source, existing):
    if source not in _scripts:
        text = (ROOT / source).read_text()
        done = subprocess.run(["chezmoi", "--source", str(source_slice.source_for(text)), "execute-template", "--override-data",
                               json.dumps({"profile": "personal", "hub": {"enabled": False}, "t3Hub": {"enabled": False}})], input=text, capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        _scripts[source] = done.stdout
    with tempfile.NamedTemporaryFile("w", suffix=".sh") as script:  # the Codex installer runs itself again by name
        script.write(_scripts[source])
        script.flush()
        done = subprocess.run(["sh", script.name], input=existing, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stdout


class Gate(unittest.TestCase):
    HARNESSES = ("claude", "codex", "cursor", "antigravity", "pi")
    force_subprocess = False

    def setUp(self):
        self.force_subprocess = type(self).force_subprocess
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.hooks = self.home / ".local/share/agent-harness/hooks"
        self.hooks.mkdir(parents=True)
        for name in ("t3_text_gate.py", "t3_text_leak.py", "t3_text_header.py", "guard_deadline.py"):
            shutil.copy(HOOKS / name, self.hooks / name)
        shutil.copy(HOOKS / "executable_vouch_adapter.py", self.hooks / "vouch_adapter.py")
        shutil.copy(HOOKS / "antigravity_payload.py", self.hooks / "antigravity_payload.py")  # how Antigravity's calls are read
        (self.hooks.parent / "public-text-classes.json").write_text(public_text_table.render())
        (self.hooks.parent / "seats").mkdir(exist_ok=True)
        shutil.copy(HOOKS / "caller_limits.py", self.hooks)
        shutil.copy(ROOT / "dot_local/share/agent-harness/agents.json", self.hooks.parent)
        shutil.copy(ROOT / "dot_local/share/agent-harness/seats/seats.json", self.hooks.parent / "seats")
        self.lib = self.home / ".local/share/gh-wrapper/lib"
        shutil.copytree(ROOT / "scripts/gh-wrapper-lib", self.lib, ignore=shutil.ignore_patterns("__pycache__"))
        self.checker = self.home / ".local/bin/public-text-check"
        self.checker.parent.mkdir(parents=True)
        shutil.copy(ROOT / "dot_local/bin/executable_public-text-check", self.checker)
        (self.home / "bin").mkdir()
        (self.home / "bin/gh").write_text(FAKE_GH)
        (self.home / "bin/gh").chmod(0o755)
        self.work = self.home / "work"
        self.work.mkdir()

    def remote(self, url):
        subprocess.run(["git", "init", "-q", str(self.work)], check=True)
        subprocess.run(["git", "-C", str(self.work), "config", "remote.origin.url", url], check=True)

    def _run_hook_real(self, harness, raw, run_env):
        command = ["/usr/bin/python3", "-I", str(self.hooks / "t3_text_gate.py"), "--harness", "pi"] if harness == "pi" else ["sh", "-c", COMMANDS[harness]]
        return subprocess.run(command, input=raw, capture_output=True, text=True, timeout=90, cwd=self.home, env=run_env)

    def _run_hook_inproc(self, harness, raw, run_env):
        """Run t3_text_gate.py (and public-text-check when unmodified) in this process, mirroring COMMANDS[harness] on PASS/refusal exits."""
        script = self.hooks / "t3_text_gate.py"
        code = inproc.compiled(script.read_text(encoding="utf-8"), str(script))
        checker_real = os.path.realpath(str(self.checker))

        def popen_wrapper(command, *args, **kw):
            global _REAL_CHECKER_RAN
            if (not args and isinstance(command, list) and len(command) >= 3
                    and command[0] == sys.executable and command[1] == "-I"
                    and os.path.realpath(command[2]) == checker_real
                    and kw.get("stdout") is subprocess.DEVNULL and kw.get("stderr") is subprocess.PIPE
                    and kw.get("text") is True and self.checker.read_bytes() == _CHECKER_BYTES):
                if not _REAL_CHECKER_RAN:
                    _REAL_CHECKER_RAN = True
                    return _GENUINE_POPEN(command, *args, **kw)
                done = inproc.run_script(command[2], *command[3:], input="", env=kw.get("env"), isolated=True, bytecode=False)
                return _InprocPopen(done.returncode, done.stderr)
            return _GENUINE_POPEN(command, *args, **kw)

        stdin = io.TextIOWrapper(io.BytesIO(raw.encode("utf-8")), encoding="utf-8")
        out_buf, err_buf = io.BytesIO(), io.BytesIO()
        stdout = io.TextIOWrapper(out_buf, encoding="utf-8", newline="\n")
        stderr = io.TextIOWrapper(err_buf, encoding="utf-8", errors="backslashreplace", newline="\n", line_buffering=True, write_through=True)
        before_path, before_flag, before_cwd = list(sys.path), sys.dont_write_bytecode, os.getcwd()
        before_argv, before_stdin = sys.argv, sys.stdin
        before_atexit, before_popen = atexit.register, subprocess.Popen
        before_main, before_modules = sys.modules["__main__"], set(sys.modules)
        before_alarm, before_timer = signal.getsignal(signal.SIGALRM), signal.getitimer(signal.ITIMER_REAL)
        home_prefix = os.path.realpath(str(self.home)) + os.sep
        stashed = {}
        for name in list(sys.modules):
            if name in _HOOK_MODULES or name.startswith("t3_text_"):
                stashed[name] = sys.modules.pop(name)
        importlib.invalidate_caches()
        sys.dont_write_bytecode = True
        main_mod = types.ModuleType("__main__")
        main_mod.__file__ = str(script)
        sys.modules["__main__"] = main_mod
        rc = 0
        try:
            with contextlib.ExitStack() as stack:
                stack.enter_context(inproc.environment(run_env))
                stack.enter_context(contextlib.redirect_stdout(stdout))
                stack.enter_context(contextlib.redirect_stderr(stderr))
                stack.enter_context(inproc.compiled_imports())
                sys.argv = [str(script), "--harness", harness]
                sys.stdin = stdin
                atexit.register = lambda *a, **kw: None
                subprocess.Popen = popen_wrapper
                os.chdir(self.home)
                try:
                    exec(code, main_mod.__dict__)
                except SystemExit as exc:
                    if exc.code is None:
                        rc = 0
                    elif isinstance(exc.code, int):
                        rc = exc.code
                    else:
                        print(exc.code, file=sys.stderr)
                        rc = 1
                except BaseException:
                    traceback.print_exc()
                    rc = 1
                finally:
                    stdout.flush()
                    stderr.flush()
        finally:
            sys.argv, sys.stdin = before_argv, before_stdin
            atexit.register, subprocess.Popen = before_atexit, before_popen
            os.chdir(before_cwd)
            signal.setitimer(signal.ITIMER_REAL, *before_timer)
            signal.signal(signal.SIGALRM, before_alarm)
            sys.path[:], sys.dont_write_bytecode = before_path, before_flag
            for name in set(sys.modules) - before_modules:
                mod = sys.modules.get(name)
                mod_file = getattr(mod, "__file__", None)
                if name in _HOOK_MODULES or name.startswith("t3_text_") or (mod_file and os.path.realpath(mod_file).startswith(home_prefix)):
                    sys.modules.pop(name, None)
            sys.modules["__main__"] = before_main
            sys.modules.update(stashed)
        out = out_buf.getvalue().decode("utf-8", "replace")
        err = err_buf.getvalue().decode("utf-8", "replace")
        if harness == "pi":
            return subprocess.CompletedProcess([str(script), "--harness", harness], rc, out, err)
        refuse_rc = 0 if harness in ("cursor", "antigravity") else 2
        if rc == 10:
            if harness == "antigravity":
                return subprocess.CompletedProcess([str(script), "--harness", harness], 0, out + "{}\n", err)
            return subprocess.CompletedProcess([str(script), "--harness", harness], 1 if harness == "cursor" else 0, out, err)
        if rc == refuse_rc:
            return subprocess.CompletedProcess([str(script), "--harness", harness], refuse_rc, out, err)
        return self._run_hook_real(harness, raw, run_env)

    def run_hook(self, harness, tool_name, tool_input, raw=None, **env):
        """(refusal text or None) as the harness would read the hook's answer. Pi's extension reads the gate's own exit codes."""
        raw = raw if raw is not None else json.dumps(payload_of(harness, tool_name, tool_input, str(self.work)))
        base = {k: v for k, v in os.environ.items() if not k.startswith(("T3_TEXT_", "PUBLIC_TEXT_", "XDG_", "AGENT_HARNESS_"))}
        run_env = {**base, "HOME": str(self.home), "PATH": "%s:%s" % (self.home / "bin", os.environ["PATH"]), **env}
        use_real = (old_suite.OLD or self.force_subprocess or harness not in _REAL_HOOK_RAN
                    or not (self.hooks / "t3_text_gate.py").is_file() or not (self.hooks / "vouch_adapter.py").is_file())
        if use_real:
            if not self.force_subprocess and (self.hooks / "t3_text_gate.py").is_file() and (self.hooks / "vouch_adapter.py").is_file():
                _REAL_HOOK_RAN.add(harness)
            done = self._run_hook_real(harness, raw, run_env)
        else:
            done = self._run_hook_inproc(harness, raw, run_env)
        self.output = done.stdout + done.stderr
        if harness == "antigravity":
            self.assertEqual(done.returncode, 0, done.stderr)
            answer = json.loads(done.stdout)
            if not answer:
                return None
            self.assertEqual((set(answer), answer["decision"]), ({"decision", "reason"}, "deny"))
            self.assertTrue(answer["reason"].strip())
            return answer["reason"]
        if harness == "cursor" and done.returncode == 0:
            answer = json.loads(done.stdout)
            self.assertEqual(answer["permission"], "deny")
            return answer["agent_message"]
        if done.returncode == 2 and harness != "cursor":
            return done.stderr
        self.assertEqual(done.returncode, {"cursor": 1, "pi": 10}.get(harness, 0), done.stderr)
        return None

    def call(self, harness, tool, args, **env):
        return [self.run_hook(harness, name, tool_input, **env) for name, tool_input in shell_names(harness, tool, args)]

    def rows(self):
        path = self.home / ".local/state/agent-harness/guard.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def switch(self, word):
        """What the gh wrapper's installer writes: `on` turns the header rule on. No file, as in the other classes, is off."""
        path = self.home / ".config/gh-wrapper/policy"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(word + "\n")

    def policy_rows(self):
        path = self.home / ".local/state/gh-wrapper/policy.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def assert_text_kept_out(self, text):
        written = [p for p in self.home.rglob("*") if p.is_file() and ".local/share" not in str(p) and text in p.read_text(errors="replace")]
        self.assertEqual(written, [])
        self.assertNotIn(text, self.output)


class Refusals(Gate):
    def test_local_chat_delivery_asks_for_purpose_and_passes_an_immediate_send(self):
        clients = self.hooks.parent / "workflow_clients"
        clients.mkdir()
        shutil.copy(ROOT / "dot_local/share/agent-harness/workflow_clients/notice_delivery.py", clients)
        state = self.home / ".local/state/agent-ops"
        state.mkdir(parents=True, exist_ok=True)
        (state / "notice-minutes").write_text("20")
        queue = state / "waiting-coordinator.json"
        queued = []
        for harness in self.HARNESSES:
            args = {"threadId":"coord", "message":"private"}
            for fields, allowed in [
                ({}, False),
                ({"clientRequestId":"routine-123"}, False),
                ({"clientRequestId":"correction-123"}, True),
                ({"message":"URGENT: help"}, True),
                ({"message":"READY FOR REVIEW: first draft"}, True),
                ({"message":"ready for review: #1372"}, True),
                ({"message":"Ready for review later"}, False),
                ({"message":"Status: ready for review: first draft"}, False),
                ({"message":"BLOCKED: waiting on decision"}, True),
                ({"message":"FOR MICHAEL: result ready"}, True),
                ({"message":"ANSWER: yes, it can wait"}, True),
                ({"message":"Urgent, this computer is overloaded"}, True),
                ({"message":"Stop codex now"}, True),
                ({"mode":"steer"}, True),
                ({"message":"[alert-steward] EtcdNodeCpuBusy"}, True),
                ({"message":"[Automatic, Homelab Lead's storage alarm, no model] STOP"}, True),
                ({"clientRequestId":"now-123"}, True),
                ({"message":"[coordinator-clear:run] Fresh start", "freshContext":True,
                  "clientRequestId":"coordinator-clear-run"}, True),
                ({"threadId":"peer"}, True),
            ]:
                message = {**args, **fields}
                for name, payload in shell_names(harness, "t3_thread_send", message):
                    with self.subTest(harness=harness, tool=name, fields=fields):
                        refusal = self.run_hook(harness, name, payload, AGENT_COORDINATOR_THREAD_ID="coord",
                                                T3CODE_THREAD_ID=harness)
                        previous = queued
                        queued = json.loads(queue.read_text()) if queue.exists() else []
                        self.assertEqual(queued[:len(previous)], previous)
                        added = [(entry["sender"], entry["text"]) for entry in queued[len(previous):]]
                        self.assertEqual(added, [] if allowed else [(harness, message["message"])])
                        if allowed:
                            self.assertIsNone(refusal)
                        else:
                            self.assertIn("do not resend, unless it is urgent", refusal)
                            self.assertIn("URGENT:", refusal)
        self.assertNotIn("private", (state/"workflows.jsonl").read_text())


    def test_a_key_in_each_text_field_is_refused_in_every_harness_and_named_by_field_and_line_only(self):
        for harness in self.HARNESSES:
            for tool, (args, fields) in TOOL_FIELDS.items():
                with self.subTest(harness=harness, tool=tool):
                    for field in fields:
                        args = with_text(args, field, "First line.\r\nThe key is %s here." % KEY)
                    for refusal in self.call(harness, tool, args):
                        self.assertEqual(re.findall(r"^  (.+) line 2: key or token$", refusal, re.M), fields)
                        self.assertRegex(refusal, r'A false hit: .+\n  PUBLIC_TEXT_SKIP="reason" \S')
                        row = self.rows()[-1]
                        self.assertEqual((row["action"], row["rule"], row["tool"], row["harness"]), ("refuse", "t3-text-leak", tool, harness))
                        self.assertEqual(row["matched"], [{"field": field, "line": 2, "class": "key or token"} for field in fields])
                        self.assert_text_kept_out(KEY)

    def test_every_hit_in_one_call_is_named(self):
        args = {"verdict": "comment", "body": "ok\nread /home/someone/notes", "comments": [{"path": "a", "line": 1, "body": "fine"}, {"path": "a", "line": 2, "body": KEY}]}
        (refusal,) = self.call("claude", "pull_request_review", args)
        self.assertIn("  body line 2: home path\n  comments[1].body line 1: key or token\n", refusal)

    def test_the_list_of_private_words_that_the_session_names_is_read_in_every_harness(self):
        terms = self.home / "mounted-terms"
        terms.write_text("zebra-host\n")
        for harness in self.HARNESSES:
            with self.subTest(harness=harness):
                for refusal in self.call(harness, "pull_request_respond", {"body": "It ran on zebra-host."}, PUBLIC_TEXT_TERMS_FILE=str(terms)):
                    self.assertIn("  body line 1: private term\n", refusal or "")

    def test_clean_text_passes_and_is_logged_without_the_text(self):
        cases = [("claude", tool) for tool in TOOL_FIELDS] + [(harness, "pull_request_review") for harness in self.HARNESSES if harness != "claude"]
        for harness, tool in cases:
            with self.subTest(harness=harness, tool=tool):
                self.assertEqual(set(self.call(harness, tool, TOOL_FIELDS[tool][0])), {None})
                self.assertEqual((self.rows()[-1]["action"], self.rows()[-1]["tool"]), ("allow", tool))
                self.assert_text_kept_out(CLEAN)

    def test_a_call_that_cannot_be_read_is_refused(self):
        for harness in self.HARNESSES:
            for args in ({"body": ["a list"]}, {"body": 7}):
                for refusal in self.call(harness, "pull_request_respond", args):
                    self.assertIn("could not be read", refusal)
        self.assertIn("could not be read", self.run_hook("claude", "mcp__t3-code__pull_request_review", {"comments": json.dumps([{"body": KEY}])}))
        broken = '{"tool_name":"mcp__t3-code__comment_on_issue","tool_input":{"body":"%s' % KEY
        for harness in self.HARNESSES:
            self.assertIn("could not be read", self.run_hook(harness, None, None, raw=broken))
            self.assert_text_kept_out(KEY)


class Starts(Gate):
    def updated(self, harness, tool, args):
        payload = payload_of(harness, tool, args, str(self.work))
        env = dict(os.environ, HOME=str(self.home), PATH=f"{self.home}/bin:{os.environ['PATH']}")
        env.update(T3CODE_THREAD_ID="parent", XDG_STATE_HOME=str(self.home / ".local/state"), T3CODE_HOME=str(Path(__file__).resolve().parent / "catalogs"), AGENT_HARNESS_GUARD_LOG=str(self.home / "assignments"))
        run = self._run_hook_real(harness, json.dumps(payload), env)
        self.assertEqual(run.returncode, 10 if harness == "pi" else 0, run.stderr)
        data = json.loads(run.stdout or "{}")
        if harness == "pi":
            return data.get("input")
        if harness == "cursor":
            self.assertNotIn("permission", data)
            return data.get("updated_input")
        if harness == "antigravity":
            self.assertNotIn("decision", data)
            return data.get("overwrite")
        hook = data.get("hookSpecificOutput", {})
        self.assertEqual(hook.get("permissionDecision"), "allow" if harness == "codex" and hook else None)
        return hook.get("updatedInput")

    def test_opus_starts_and_helpers(self):
        for opts in ({}, {"effort": "high"}):
            pick = {"instanceId": "claudeAgent", "model": "claude-opus-5-5", "options": {"other": True, **opts}}
            for harness in ("claude", "codex"):
                name = "mcp__t3_code__t3_thread_launch"
                launch = self.updated(harness, name, {"modelSelection": pick, "message": "hello"})
                self.assertEqual(launch["modelSelection"]["options"], {"other": True, "effort": "low"})
                self.assertEqual(launch["message"], "hello")
                self.assertIsNone(self.updated(harness, name, launch))
            helper = self.updated("claude", "Agent", {"model": "opus", "prompt": "read", **opts})
            self.assertEqual(helper, {"model": "opus", "prompt": "read", "effort": "low"})
            target = {"providerInstanceId": "claudeAgent", "model": "claude-opus-5-5"}
            if opts:
                target["options"] = opts
            job = self.updated("codex", "mcp__t3_code_direct__delegate_task", {"target": target})
            self.assertEqual(job["target"]["options"]["effort"], "low")
        self.assertTrue(re.search(installed("claude")[0][0], "Agent"))

    def test_a_new_chat_gets_the_job_its_title_names(self):
        """The cost reports take a chat's job from its own Job line. A lead the Coordinator started by hand had none until the board comment came."""
        state = self.home / ".local/state/agent-ops"
        state.mkdir(parents=True, exist_ok=True)
        name = "mcp__t3-code__t3_thread_launch"
        def message(title, text, harness="claude", caller="parent"):
            (state / "coordinator-thread-id").write_text(caller + "\n")
            result = self.updated(harness, name, {"title": title, "message": text})
            return result and result["message"]
        for harness in ("claude", "codex"):
            self.assertEqual(message("Pace fits (AGENT-713)", "Seat: Builder — x\nGo", harness), "Seat: Builder — x\nJob: AGENT-713\nGo")
        self.assertEqual(message("Pace fits (AGENT-713)", "Do it"), "Seat: Lead\nJob: AGENT-713\nDo it")
        self.assertEqual(message("Pace fits (AGENT-713)", "SEAT: LEAD\nGo"), "SEAT: LEAD\nJob: AGENT-713\nGo", "the seat stays the first line, which the watchdog and the pace check read in any case")
        self.assertEqual(message("Pace fits (AGENT-713)", "Do it", caller="somebody-else"), "Job: AGENT-713\nDo it")
        for title, text in [("Backlog (AGENT-718, 703)", "Seat: Lead\nGo"), ("Two (AGENT-7/8)", "Seat: Lead\nGo"), ("AGENT-7 and AGENT-8", "Seat: Lead\nGo"), ("No item", "Seat: Lead\nGo"),
                            ("One (AGENT-7)", "Seat: Lead\nJob: AGENT-9\nGo"), ("AGENT-7/AGENT-8", "Seat: Lead\nGo"),
                            ("One (AGENT-7)", "Seat: Lead\nBoard item: AGENT-8, AGENT-9\nGo"), ("One (AGENT-7)", "Seat: Lead\nItem: AGENT-8\nItem: AGENT-9\nGo"), ("One (AGENT-7)", "Seat: Lead\n" + "x\n" * 12 + "Job: AGENT-9")]:
            self.assertIsNone(message(title, text), (title, text))
        for title in ("One (AGENT-7)", "No item"):
            self.assertEqual(message(title, "Seat: Lead\nBoard item: AGENT-9 (hard-build)\nGo"), "Seat: Lead\nJob: AGENT-9\nBoard item: AGENT-9 (hard-build)\nGo", "the brief's own item, before the title")
        self.assertIn("Job: AGENT-9\n", message("One (AGENT-7)", "Seat: Lead\n" + "x\n" * 12 + "Board item: AGENT-9\n"), "a late item line too")
        batch = self.updated("claude", "mcp__t3-code__create_threads", {"threads": [{"title": "One (AGENT-7)", "prompt": "Seat: Lead\nGo"}, {"title": "None", "prompt": "Seat: Lead\nGo"}]})
        self.assertEqual([row["prompt"] for row in batch["threads"]], ["Seat: Lead\nJob: AGENT-7\nGo", "Seat: Lead\nGo"])
        self.assertIsNone(self.updated("claude", "mcp__t3-code__delegate_task", {"title": "Read (AGENT-7)", "task": "read"}), "T3 keeps a helper's parent")

    def test_a_start_from_google_knows_its_caller_in_t3s_shared_process(self):
        t3_store.add(self.home / "t3", "orchestration_v2_projection_provider_threads", thread_id="mcp:coordinator", driver="antigravity", updated_at="1", payload_json=json.dumps({"nativeThreadRef": {"nativeId": "root"}}))
        t3_store.add(self.home / "t3", "orchestration_v2_projection_runs", thread_id="mcp:coordinator", ordinal=1,
                     payload_json=json.dumps({"modelSelection": {"instanceId": "antigravity", "model": "gemini-4-neon", "options": [{"id": "thought_level", "value": "high"}]}}))
        state = self.home / ".local/state/agent-ops"
        state.mkdir(parents=True, exist_ok=True)
        (state / "coordinator-thread-id").write_text("mcp:coordinator\n")
        tool, args = shell_names("antigravity", "t3_thread_launch", {"title": "One (AGENT-7)", "message": "Do it", "modelSelection": {}})[0]
        shutil.copytree(Path(__file__).resolve().parent / "catalogs", self.home / "t3", dirs_exist_ok=True)
        for root, first in (("root", "Seat: Lead\\nJob: AGENT-7"), ("nobody", "Job: AGENT-7\\nDo it")):
            env = dict(os.environ, HOME=str(self.home), T3CODE_HOME=str(self.home / "t3"), XDG_STATE_HOME=str(self.home / ".local/state"), GEMINI_HOME="/x/userdata/providers/antigravity/a")
            env.pop("T3CODE_THREAD_ID", None)
            run = self._run_hook_real("antigravity", json.dumps({**payload_of("antigravity", tool, args, str(self.work)), "rootConversationId": root}), env)
            self.assertIn(first, run.stdout.replace("\\\\n", "\\n"), run.stderr)
            self.assertEqual(bool(re.search(r'thought_level\W+medium', run.stdout)), root == "root", "the level of the chat that starts it, at our own setting")

    def test_a_google_post_and_message_are_checked_without_the_file_that_finds_the_chat(self):
        clients = self.hooks.parent / "workflow_clients"
        clients.mkdir(exist_ok=True)
        shutil.copy(ROOT / "dot_local/share/agent-harness/workflow_clients/notice_delivery.py", clients)
        state = self.home / ".local/state/agent-ops"
        state.mkdir(parents=True, exist_ok=True)
        (state / "notice-minutes").write_text("20")
        (state / "coordinator-thread-id").write_text("mcp:coord\n")
        env = {**os.environ, "HOME": str(self.home), "T3CODE_HOME": str(self.home / "t3"), "XDG_STATE_HOME": str(self.home / ".local/state"), "GEMINI_HOME": "/x/userdata/providers/antigravity/a"}
        for name in ("T3CODE_THREAD_ID", "AGENT_COORDINATOR_THREAD_ID"):
            env.pop(name, None)
        def answer(tool, args):
            return json.loads(self._run_hook_real("antigravity", json.dumps({**payload_of("antigravity", *shell_names("antigravity", tool, args)[0], str(self.work)), "rootConversationId": "root"}), env).stdout)
        lookup = self.hooks / "caller_limits.py"
        for number, break_it in enumerate((lambda: None, lookup.unlink, lambda: lookup.write_text("raise ValueError")), 1):
            break_it()
            self.assertEqual(answer("create_issue", {"title": "A title", "body": "Plain text."}), {})
            self.assertIn("Saved and delivered together every 20 minutes", answer("t3_thread_send", {"threadId": "mcp:coord", "message": "Routine %d" % number})["reason"])
            self.assertEqual([row["text"] for row in json.loads((state / "waiting-coordinator.json").read_text())], ["Routine %d" % n for n in range(1, number + 1)])
            self.assertEqual(answer("t3_thread_send", {"threadId": "mcp:coord", "message": "URGENT: help"}), {})
            self.assertEqual(answer("t3_thread_send", {"threadId": "mcp:peer", "message": "Hello"}), {})

    def test_batch_and_remote_choices(self):
        t3 = self.home / "bin/t3"
        t3.write_text("""#!/bin/sh
echo '[{"label":"agent-host","environmentId":"personal"},{"label":"office","environmentId":"work"}]'
""")
        t3.chmod(0o755)
        drivers = {"thought_level": "antigravity", "effort": "claudeAgent", "reasoningEffort": "codex"}
        targets = [{"target": {"driverKind": drivers[k], "model": m, "environmentId": env, "options": {k: "high"}}}
                   for m, k, env in [("gemini-4-neon", "thought_level", "personal"), ("gpt-6.3-astra", "reasoningEffort", None),
                                     ("gemini-4-neon", "thought_level", "work"), ("claude-sonnet-5-5", "effort", None)]]
        result = self.updated("claude", "mcp__t3-code__create_threads", {"threads": targets})["threads"]
        self.assertEqual(result[0]["target"]["options"], {"thought_level": "medium"})
        self.assertEqual(result[1]["target"]["options"], {"reasoningEffort": "medium"})
        self.assertEqual(result[2:], targets[2:])
        self.assertIsNone(self.updated("claude", "mcp__t3-code__t3_thread_launch", {"environmentId": "work", "modelSelection": targets[0]["target"]}))
        self.assertIsNone(self.updated("claude", "mcp__t3-code__t3_thread_launch", {"environmentId": "work", "title": "One (AGENT-7)", "message": "Go"}), "a message to the work computer stays as written")
        self.assertIsNone(self.updated("claude", "mcp__t3-code__t3_thread_send", {"modelSelection": targets[0]["target"]}))

        t3.write_text("#!/bin/sh\nexit 1\n")
        result = self.updated("claude", "mcp__t3-code__create_threads", {"threads": targets})["threads"]
        self.assertEqual(result[0], targets[0])
        self.assertEqual(result[1]["target"]["options"], {"reasoningEffort": "medium"})
        self.assertEqual(result[2:], targets[2:])

    def test_orchestrator_neon_does_not_accept_a_thought_level(self):
        pick = {"driverKind": "antigravity", "model": "gemini-pro-orchestrator-neon"}
        self.assertIsNone(self.updated("claude", "mcp__t3-code__delegate_task", {"target": pick}))
        batch = [{"target": pick}, {"target": {**pick, "model": "gemini-4-neon"}}]
        result = self.updated("claude", "mcp__t3-code__create_threads", {"threads": batch})
        self.assertEqual(result["threads"][0], batch[0])
        self.assertEqual(result["threads"][1]["target"]["options"], {"thought_level": "medium"})

    def test_batch_records(self):
        parent = {"model": "claude-opus-5-5", "driverKind": "claudeAgent"}
        batch = [{"target": parent}, {"target": {"model": "gemini-4-neon", "driverKind": "antigravity"}},
                 {"target": {**parent, "options": {"effort": "high"}}}]
        result = self.updated("claude", "mcp__t3-code__create_threads", {"threads": batch})
        self.assertEqual([r["target"]["options"] for r in result["threads"]], [{"effort": "low"}, {"thought_level": "medium"}, {"effort": "low"}])
        start, levels = [json.loads(line) for line in (self.home / "assignments").read_text().splitlines()[-2:]]
        self.assertEqual(start["action_id"], levels["action_id"])
        self.assertEqual([(c["index"], c["model"], c["from"], c["to"]) for c in levels["changes"]],
                         [(0, parent["model"], None, "low"), (1, "gemini-4-neon", None, "medium"), (2, parent["model"], "high", "low")])

    def test_pi_and_cursor_start_shapes(self):
        for harness in ("pi", "cursor"):
            for instance in ("claude-hub", "claudeAgent"):
                pick = {"providerInstanceId": instance, "model": "claude-opus-5-5", "options": {"effort": "high"}}
                for tool, args in shell_names(harness, "delegate_task", {"target": pick}):
                    result = self.updated(harness, tool, args)
                    if tool == "CallDynamicTool":
                        self.assertEqual(result["namespace"], args["namespace"])
                        result = result["arguments"]
                        if isinstance(result, str):
                            result = json.loads(result)
                    self.assertEqual(result["target"], {**pick, "options": {"effort": "low"}})

    def test_direct_choice_and_fork_are_unchanged(self):
        pick = {"instanceId": "claudeAgent", "model": "claude-opus-5-5", "options": {"effort": "high"}}
        self.assertIsNone(self.updated("claude", "Agent", {"subagent_type": "fork", "model": "opus", "effort": "high"}))
        self.assertEqual(json.loads((self.home / "assignments").read_text().splitlines()[-1])["fork_inherits_effort"], [0])
        self.assertIsNone(self.updated("codex", "thread.start", {"modelSelection": pick}))
        self.assertIsNone(self.updated("claude", "mcp__t3-code__t3_thread_send", {"modelSelection": pick}))

    def test_antigravity_wrappers_preserve_arguments(self):
        for level in ("low", "high", None):
            pick = {"providerInstanceId": "antigravity", "model": "gemini-4-neon"}
            if level:
                pick["options"] = {"thought_level": level}
            for tool, args in shell_names("antigravity", "delegate_task", {"target": pick, "task": "read"}):
                updated = self.updated("antigravity", tool, args)
                for key in ("Arguments", "arguments"):
                    if key in updated:
                        value = updated[key]
                        updated = json.loads(value) if isinstance(value, str) else value
                self.assertEqual(updated, {"task": "read", "target": {**pick, "options": {"thought_level": "medium"}}})

    def test_only_first_line_seats_are_redirected(self):
        for harness in self.HARNESSES:
            for tool, args, flag in [
                ("t3_thread_launch", {"message": "Seat: Lead — model\nBoard item: JOB-3\nJob: JOB-3"}, "--start"),
                ("delegate_task", {"task": "Seat: Fresh player — model\nJOB-3"}, "--player"),
                ("create_threads", {"threads": [{"prompt": "Seat: Test player\nJOB-3"}]}, "--player"),
            ]:
                # The previous installation has no start-capable picker yet.
                self.assertEqual(set(self.call(harness, tool, args)), {None})
            for text in ["Seat: Reviewer", "Help me now\nSeat: Lead", "Seat: Leader"]:
                self.assertEqual(set(self.call(harness, "delegate_task", {"task": text})), {None})

    def test_installed_launch_check_and_picker(self):
        binary = Path(os.environ.get("LEAD_NEXT_BINARY", Path.home() / ".local/share/blood/bin/lead-next"))
        if not binary.is_file():
            self.skipTest("lead-next is not installed")
        picker = self.home / ".local/share/blood/bin/lead-next"
        picker.parent.mkdir(parents=True)
        shutil.copy(binary, picker)
        history = self.home / ".local/state/steward-checks/allowances/history.jsonl"
        history.parent.mkdir(parents=True)
        history.write_text('{"at":"2026-12-25T06:58:00Z","account":"example"}\n')
        self.force_subprocess = True
        def launch(tool, field, seat):
            return self.call("claude", tool, {field: f"Seat: {seat} — model\nJOB-3 private brief"}, PATH=f"{picker.parent}:{os.environ['PATH']}")[0]
        self.assertIn("--start JOB-3", launch("t3_thread_launch", "message", "Lead"))
        self.assertIn("--player JOB-3", launch("delegate_task", "task", "Test player"))
        self.assertIsNone(launch("delegate_task", "task", "Lead"))
        history.with_name("manual").touch()
        self.assertIsNone(launch("t3_thread_launch", "message", "Lead"))
        history.with_name("manual").unlink()
        saved = history.read_bytes()
        for data in (b'{"at":', b'{"at":"invalid","account":"example"}'):
            history.write_bytes(data)
            self.assertIsNone(launch("t3_thread_launch", "message", "Lead"))
            self.assertEqual(self.rows()[-1]["action"], "error")
        history.unlink()
        history.mkdir()
        self.assertIsNone(launch("t3_thread_launch", "message", "Lead"))
        history.rmdir()
        history.write_bytes(saved)
        picker.write_bytes(b"invalid executable")
        self.assertIsNone(launch("t3_thread_launch", "message", "Lead"))
        rows = self.rows()
        self.assertNotIn("private brief", json.dumps(rows))
        self.assertEqual([r.get("reason") for r in rows], ["redirect", "redirect", "permitted", "manual"] + ["check failed"] * 4)
        self.assertEqual([r["action"] for r in rows], ["refuse", "refuse", "allow", "override"] + ["error"] * 4)
        self.assertEqual(len({r["action_id"] for r in rows}), len(rows))

    def test_delegates_launch_gate_decision_to_lead_next_check_launch(self):
        picker = self.home / ".local/share/blood/bin/lead-next"
        picker.parent.mkdir(parents=True, exist_ok=True)
        seen = self.home / "seen-check-launch.json"
        picker.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "if sys.argv[1:2] != ['--check-launch'] or len(sys.argv) != 3: sys.exit(2)\n"
            "payload = json.loads(sys.stdin.read())\n"
            f"open({str(seen)!r}, 'w').write(json.dumps([sys.argv[2], payload]))\n"
            "if 'BLOCK' in json.dumps(payload):\n"
            "    print('Use lead-next --start JOB-7 BRIEF_FILE --rank N')\n",
            encoding="utf-8",
        )
        picker.chmod(0o755)
        history = self.home / ".local/state/steward-checks/allowances/history.jsonl"
        history.parent.mkdir(parents=True, exist_ok=True)
        history.write_text('{"at":"2026-12-25T06:58:00Z","account":"example"}\n', encoding="utf-8")
        path_with_picker = "%s:%s:%s" % (picker.parent, self.home / "bin", os.environ["PATH"])
        (refusal,) = self.call("claude", "t3_thread_launch", {"message": "BLOCK JOB-7"}, PATH=path_with_picker)
        self.assertEqual(refusal.strip(), "Use lead-next --start JOB-7 BRIEF_FILE --rank N")
        self.assertEqual(json.loads(seen.read_text()), ["t3_thread_launch", {"message": "BLOCK JOB-7"}])
        self.assertEqual((self.rows()[-1]["action"], self.rows()[-1]["rule"], self.rows()[-1]["tool"]), ("refuse", "lead-next", "t3_thread_launch"))
        self.assertEqual(self.call("claude", "t3_thread_launch", {"message": "ALLOW"}, PATH=path_with_picker), [None])


class Untouched(Gate):
    def test_another_tool_and_a_call_with_no_text_pass_with_nothing_run_or_logged(self):
        self.checker.unlink()
        for harness in self.HARNESSES:
            for tool, args in NO_TEXT:
                with self.subTest(harness=harness, tool=tool):
                    self.assertEqual(set(self.call(harness, tool, args)), {None})
            for name, args in (("mcp__t3-code__t3_thread_send", {"message": KEY}), ("mcp__github__create_issue", {"title": KEY}), ("Bash", {"command": "echo " + KEY})):
                if harness not in ("cursor", "antigravity"):
                    self.assertIsNone(self.run_hook(harness, name, args))
        for raw_args in ({"namespace": "github", "toolName": "create_issue", "arguments": {"title": KEY}}, {"namespace": "x", "toolName": "y", "arguments": "{"}):
            self.assertIsNone(self.run_hook("cursor", "CallDynamicTool", raw_args))
        for name, args in (("mcp_t3-code_t3_thread_send", {"message": KEY}), ("call_mcp_tool", {"ServerName": "github", "ToolName": "create_issue", "Arguments": {"title": KEY}})):
            self.assertIsNone(self.run_hook("antigravity", name, args))
        self.assertEqual(self.rows(), [])


class Broken(Gate):
    def _refused_only_with_text_harnesses(self, reason, harnesses, **env):
        for harness in harnesses:
            with self.subTest(harness=harness):
                for refusal in self.call(harness, "pull_request_respond", {"body": CLEAN}, **env):
                    self.assertIn(reason, refusal)
                for tool, args in NO_TEXT:
                    self.assertEqual(set(self.call(harness, tool, args, **env)), {None})
        if "antigravity" in harnesses:
            # Valid JSON as somebody may write it by hand.
            spaced = '{"name" : "pull_request_respond" , "arguments" : {"body" : "%s"}}' % CLEAN
            self.assertIn(reason, self.run_hook("antigravity", "call_mcp_tool", {"ServerName": "t3-code", "ToolName": "tool_call", "Arguments": spaced}, **env))

    def _refused_only_with_text_talk(self, **env):
        # A message or a brief that only talks about such a tool, also with a title of its own.
        talk = "Use pull_request_create with the existing body"
        quoted = 'Use pull_request_create with {"body": "Ready for review"} and the "title" field'
        for tool, args in (("t3_thread_send", {"message": talk}), ("t3_thread_send", {"message": quoted}), ("t3_thread_launch", {"title": "Open it", "message": talk})):
            for name, tool_input in shell_names("antigravity", tool, args):
                with self.subTest(harness="antigravity", name=name, tool=tool, tool_input=tool_input):
                    self.assertIsNone(self.run_hook("antigravity", name, tool_input, **env))

    def refused_only_with_text(self, reason, **env):
        self._refused_only_with_text_harnesses(reason, ("claude", "codex", "cursor", "antigravity"), **env)
        self._refused_only_with_text_talk(**env)

    def test_a_missing_checker(self):
        self.checker.unlink()
        self.refused_only_with_text("public-text-check is missing")
        self.assertIn('T3_TEXT_LEAK_OFF="reason"', self.output + self.call("claude", "pull_request_respond", {"body": CLEAN})[0])
        self.assertEqual((self.rows()[-1]["action"], self.rows()[-1]["rule"]), ("error", "t3-text-leak"))

    def test_a_checker_that_fails(self):
        (self.hooks.parent / "public-text-classes.json").unlink()
        self.refused_only_with_text("could not check the text (exit 2")

    def test_older_vouch_adapter_reports_mismatch_and_logs_row(self):
        adapter = self.hooks / "vouch_adapter.py"
        adapter.write_text(adapter.read_text().replace("def log_row(", "def not_there_yet("))
        for harness in self.HARNESSES:
            with self.subTest(harness=harness):
                before = len(self.rows())
                self.assertEqual(set(self.call(harness, "pull_request_respond", {"number": 5, "body": KEY})), {None})
                self.assertIn("t3-text-gate: warning:", self.output)
                self.assertIn("vouch_adapter.py", self.output)
                rows = self.rows()[before:]
                self.assertTrue(rows, "expected a guard log row when stepping aside for older vouch_adapter.py")
                self.assertEqual((rows[-1]["action"], rows[-1]["rule"], rows[-1]["harness"]), ("error", "t3-text-gate", harness))
                self.assertIn("vouch_adapter.py", rows[-1]["reason"])
                self.assert_text_kept_out(KEY)

    def test_older_public_text_classes_without_key_class_refuses_and_reports_mismatch(self):
        classes_file = self.hooks.parent / "public-text-classes.json"
        table = json.loads(classes_file.read_text(encoding="utf-8"))
        table["classes"] = [row for row in table["classes"] if row.get("name") != "key or token"]
        classes_file.write_text(json.dumps(table), encoding="utf-8")
        reason = 'public-text-classes.json is missing the "key or token" class'
        self.refused_only_with_text(reason)
        for harness in self.HARNESSES:
            with self.subTest(harness=harness):
                for refusal in self.call(harness, "pull_request_respond", {"number": 5, "body": KEY}):
                    self.assertIn(reason, refusal)
                row = self.rows()[-1]
                self.assertEqual((row["action"], row["rule"], row["harness"]), ("error", "t3-text-leak", harness))
                self.assertIn("key or token", row["reason"])
                self.assert_text_kept_out(KEY)

    def test_healthy_install_passes_without_mismatch_warning(self):
        for harness in self.HARNESSES:
            with self.subTest(harness=harness):
                self.assertEqual(set(self.call(harness, "pull_request_respond", {"number": 5, "body": CLEAN})), {None})
                self.assertNotIn("t3-text-gate: warning:", self.output)
                self.assertNotIn("incomplete", self.output)
                row = self.rows()[-1]
                self.assertEqual((row["action"], row["rule"], row["harness"]), ("allow", "t3-text-leak", harness))
                for refusal in self.call(harness, "pull_request_respond", {"number": 5, "body": KEY}):
                    self.assertIn("key or token", refusal)
                    self.assert_text_kept_out(KEY)

    def test_a_missing_check_file(self):
        (self.hooks / "t3_text_leak.py").unlink()
        self.refused_only_with_text("the check broke: ModuleNotFoundError")

    def _assert_broken_gate(self, text):
        self.force_subprocess = True
        gate = self.hooks / "t3_text_gate.py"
        gate.unlink() if text is None else gate.write_text(text)
        self.refused_only_with_text("the check of its public text did not run")
        for body in (CLEAN, 'T3 has {"namespace": "t3-code", "toolName": "create_issue"}'):
            self.assertIsNone(self.run_hook("cursor", "CallDynamicTool", {"namespace": "x", "toolName": "create_issue", "arguments": {"body": body}}))

    def test_a_missing_gate(self):
        self._assert_broken_gate(None)

    def test_a_syntax_error_gate(self):
        self._assert_broken_gate("syntax error here")

    def test_a_nonzero_exit_gate(self):
        self._assert_broken_gate("raise SystemExit(1)")

    def test_a_killed_gate(self):
        self._assert_broken_gate("import os; os.kill(os.getpid(), 9)")

    def test_a_refusal_without_the_gate_is_one_row_without_the_text_and_a_call_that_passes_is_none(self):
        self.force_subprocess = True
        (self.hooks / "t3_text_gate.py").unlink()
        log, other = self.home / ".local/state/agent-harness/guard.jsonl", self.home / "other/log.jsonl"
        for harness in ("claude", "codex", "cursor", "antigravity"):
            want = {"action": "error", "rule": "t3-text-gate", "tool": None, "harness": harness, "cwd": None, "reason": "did not run"}
            for name, tool_input in shell_names(harness, "create_issue", {"title": KEY, "body": KEY}):
                for path, env in ((log, {}), (other, {"AGENT_HARNESS_GUARD_LOG": str(other)})):
                    with self.subTest(harness=harness, name=name, tool_input=tool_input, log=path.name):
                        self.assertIn("did not run", self.run_hook(harness, name, tool_input, **env))
                        (row,) = [json.loads(line) for line in path.read_text().splitlines()]
                        self.assertRegex(row.pop("ts"), r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
                        self.assertEqual(row, want)
                        self.assert_text_kept_out(KEY)
                        path.unlink()
            for tool, args in NO_TEXT:
                self.assertEqual(set(self.call(harness, tool, args)), {None})
            self.assertEqual(self.rows(), [])

    def test_a_log_that_cannot_be_written_changes_no_answer(self):
        for gate in ("there", "missing"):
            if gate == "missing":
                (self.hooks / "t3_text_gate.py").unlink()
            for harness in ("claude", "codex", "cursor", "antigravity"):
                for name, tool_input in shell_names(harness, "pull_request_respond", {"body": ["not text"]}):
                    with self.subTest(gate=gate, harness=harness, name=name):
                        self.assertIsNotNone(self.run_hook(harness, name, tool_input))
                        written = self.output
                        for log in (self.checker / "guard.jsonl", self.home):  # its folder is a file; it is itself a folder
                            self.assertIsNotNone(self.run_hook(harness, name, tool_input, AGENT_HARNESS_GUARD_LOG=str(log)))
                            self.assertEqual(self.output, written)

    def _assert_broken_adapter(self, text, slice_name):
        self.force_subprocess = True
        adapter = self.hooks / "vouch_adapter.py"
        adapter.unlink() if text is None else adapter.write_text(text)
        reason = "the check of its public text did not run"
        if slice_name == "other":
            self._refused_only_with_text_harnesses(reason, ("claude", "codex", "cursor"))
        elif slice_name == "antigravity":
            self._refused_only_with_text_harnesses(reason, ("antigravity",))
        else:
            self._refused_only_with_text_talk()

    def test_a_missing_adapter_other_harnesses(self):
        self._assert_broken_adapter(None, "other")

    def test_a_missing_adapter_antigravity_calls(self):
        self._assert_broken_adapter(None, "antigravity")

    def test_a_missing_adapter_antigravity_talk(self):
        self._assert_broken_adapter(None, "talk")

    def test_an_empty_adapter_other_harnesses(self):
        self._assert_broken_adapter("", "other")

    def test_an_empty_adapter_antigravity_calls(self):
        self._assert_broken_adapter("", "antigravity")

    def test_an_empty_adapter_antigravity_talk(self):
        self._assert_broken_adapter("", "talk")

    def test_a_crashing_adapter_other_harnesses(self):
        self._assert_broken_adapter("raise ImportError('broken')", "other")

    def test_a_crashing_adapter_antigravity_calls(self):
        self._assert_broken_adapter("raise ImportError('broken')", "antigravity")

    def test_a_crashing_adapter_antigravity_talk(self):
        self._assert_broken_adapter("raise ImportError('broken')", "talk")

    def test_a_gate_still_running_at_its_limit_refuses_in_every_harness(self):
        self.force_subprocess = True
        gate = self.hooks / "t3_text_gate.py"
        gate.write_text(gate.read_text().replace("DEADLINE_S = 40", "DEADLINE_S = 1"))
        (self.hooks / "t3_text_leak.py").write_text("import signal\n\n\ndef check(call):\n    signal.pause()\n")
        for harness in self.HARNESSES:
            with self.subTest(harness=harness):
                before = len(self.rows())
                refusal = self.call(harness, "pull_request_respond", {"body": CLEAN})[0]
                self.assertIn("did not run" if harness in ("cursor", "antigravity") else "the T3 text check did not finish in 1 seconds", refusal)  # for these two the hook command answers
                self.assertEqual([self.rows()[before].get(key) for key in ("rule", "check", "timed_out_s")], ["timed-out", "T3 text check", 1])

    def test_a_checker_that_hangs_is_stopped_with_everything_it_started(self):
        self.force_subprocess = True
        leak = self.hooks / "t3_text_leak.py"
        leak.write_text(leak.read_text().replace("TIMEOUT_S = 25", "TIMEOUT_S = 1"))
        # The process it starts holds a pipe open, so the pipe ends when that process does.
        os.mkfifo(self.home / "alive")
        alive = os.open(self.home / "alive", os.O_RDONLY | os.O_NONBLOCK)
        self.addCleanup(os.close, alive)
        # real-clock: only killing the live command closes the pipe before the check expires
        (self.home / "bin/gh").write_text('#!/bin/sh\nexec 9>"$HOME/alive"\necho up >&9\nexec sleep 300\n')
        self.assertIn("did not finish", self.call("claude", "pull_request_respond", {"body": CLEAN})[0])
        self.assertEqual(os.read(alive, 100), b"up\n")
        self.assertTrue(select.select([alive], [], [], 5)[0], "the process it started still runs")
        self.assertEqual(os.read(alive, 100), b"")


class OffSwitch(Gate):
    def test_the_switch_lets_the_call_through_and_logs_the_reason(self):
        self.assertEqual(self.call("codex", "pull_request_respond", {"body": KEY}, T3_TEXT_LEAK_OFF="the table is wrong"), [None])
        row = self.rows()[-1]
        self.assertEqual((row["action"], row["rule"], row["reason"]), ("override", "t3-text-leak", "the table is wrong"))
        self.assert_text_kept_out(KEY)

    def test_the_skip_of_the_other_doors_does_not_open_this_one(self):
        self.assertIn("key or token", self.call("codex", "pull_request_respond", {"body": KEY}, PUBLIC_TEXT_SKIP="left over")[0])

    def test_an_empty_list_of_checks_lets_every_harness_send(self):
        gate = self.hooks / "t3_text_gate.py"
        self.assertIn(AFTER_CHECKS, gate.read_text())
        gate.write_text(gate.read_text().replace(AFTER_CHECKS, "CHECKS = {}\n" + AFTER_CHECKS))
        for harness in self.HARNESSES:
            tool_name, args = shell_names(harness, "pull_request_respond", {"number": 5, "body": KEY})[0]
            with self.subTest(harness=harness):
                self.assertIsNone(self.run_hook(harness, tool_name, args))

    def test_the_older_adapter_that_a_revert_puts_back_lets_every_harness_send(self):
        adapter = self.hooks / "vouch_adapter.py"
        adapter.write_text(adapter.read_text().replace("def log_row(", "def not_there_yet("))
        for harness in self.HARNESSES:
            for body in (CLEAN, KEY):
                with self.subTest(harness=harness, body=body):
                    self.assertEqual(set(self.call(harness, "pull_request_respond", {"number": 5, "body": body})), {None})

    def test_a_second_check_is_a_file_and_one_name_with_its_own_switch_and_rows(self):
        gate = self.hooks / "t3_text_gate.py"
        self.assertIn(AFTER_CHECKS, gate.read_text())
        gate.write_text(gate.read_text().replace(AFTER_CHECKS, 'CHECKS["other"] = Check(("create_issue",), vouch_adapter.log_row)\n' + AFTER_CHECKS))
        (self.hooks / "t3_text_other.py").write_text("def check(call):\n    return 'Say why.', {'fields': len(call.texts)}\n")
        self.assertIn("t3-text-other: create_issue was not sent. Say why.", self.call("claude", "create_issue", {"title": CLEAN})[0])
        self.assertEqual([(r["rule"], r["action"]) for r in self.rows()], [("t3-text-leak", "allow"), ("t3-text-other", "refuse")])
        self.assertEqual(self.call("claude", "create_issue", {"title": CLEAN}, T3_TEXT_OTHER_OFF="x"), [None])
        both = self.call("claude", "create_issue", {"title": KEY})[0]
        self.assertTrue("t3-text-leak" in both and "t3-text-other" in both)
        self.assertEqual(set(self.call("claude", "comment_on_issue", {"key": "#5", "body": CLEAN})), {None})  # not one of its tools


class Header(Gate):
    """The `header` check: a comment an agent sends with T3's own tools starts with the agent-written header."""

    HEADED = "> [!NOTE]\n> \U0001f916 Agent-assisted reply for @someone\n\n" + CLEAN
    GITHUB, JIRA = "https://github.com/acme/public/issues/5", "https://acme.atlassian.net/browse/OPS-5"

    def setUp(self):
        super().setUp()
        self.switch("on")

    def assert_rows(self, want):
        self.assertEqual([(r["outcome"], r["reason"]) for r in self.policy_rows()], want)
        (self.home / ".local/state/gh-wrapper/policy.jsonl").unlink(missing_ok=True)

    def test_a_comment_without_the_header_is_stopped_and_with_it_goes_out_in_every_harness(self):
        line = [{"path": "a", "line": 1, "body": self.HEADED}]
        table = [  # the tool, a call without the header, the same call with it, what the refusal says to do
            ("pull_request_respond", {"number": 5, "body": CLEAN}, {"number": 5, "body": self.HEADED}, "pr-thread-reply --repo OWNER/REPO --pr N"),
            ("pull_request_review", {"verdict": "comment", "body": CLEAN}, {"verdict": "comment", "body": self.HEADED}, "> [!NOTE]\n> \U0001f916 Agent-assisted reply for @LOGIN\n"),
            ("pull_request_review", {"verdict": "comment", "comments": line}, {"verdict": "comment", "body": self.HEADED, "comments": [{**line[0], "body": CLEAN}]}, "only line comments"),
            ("comment_on_issue", {"url": self.GITHUB, "body": CLEAN}, {"url": self.GITHUB, "body": self.HEADED}, "`gh api user --jq .login`")]
        for harness in self.HARNESSES:
            for tool, without, with_header, says in table:
                with self.subTest(harness=harness, tool=tool, without=without):
                    refusals = self.call(harness, tool, without)
                    for refusal in refusals:
                        self.assertIn("t3-text-header: %s was not sent. Its text does not start with the agent-written header." % tool, refusal)
                        self.assertIn(says, refusal)
                    row = self.policy_rows()[-1]
                    self.assertEqual((row["rule"], row["class"], row["harness"], row["marker"]), ("agent-header", tool, harness, True))
                    self.assertGreater(row["duration_s"], 0)
                    self.assertRegex(row["utc"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
                    self.assert_text_kept_out(CLEAN)
                    self.assert_rows([("refused", "no-header")] * len(refusals))
                    passed = self.call(harness, tool, with_header)
                    self.assertEqual(set(passed), {None})
                    self.assert_rows([("allowed", "header")] * len(passed))

    def test_the_other_t3_tools_and_calls_without_text_are_not_asked_for_it(self):
        for harness in self.HARNESSES:
            for tool, args in [(tool, TOOL_FIELDS[tool][0]) for tool in ("pull_request_create", "pull_request_update", "create_issue")] + NO_TEXT:
                with self.subTest(harness=harness, tool=tool):
                    self.assertEqual(set(self.call(harness, tool, args)), {None})
        self.assertEqual(self.policy_rows(), [])

    def test_an_issue_comment_is_checked_on_github_and_asks_for_the_link_when_the_tracker_is_not_told(self):
        for where, body, reason in (({"url": self.JIRA}, CLEAN, "other-tracker"), ({"url": self.GITHUB}, CLEAN, "no-header"), ({"key": "#5"}, CLEAN, "no-link"),
                                    ({"key": "#5"}, self.HEADED, "no-link"), ({"url": self.GITHUB, "key": "#5"}, self.HEADED, "header")):
            with self.subTest(where=where, reason=reason):
                (refusal,) = self.call("claude", "comment_on_issue", {**where, "body": body})
                self.assertEqual(refusal is None, reason in ("other-tracker", "header"))
                if reason == "no-link":
                    self.assertIn("Send it again with the issue's link in `url`", refusal)
                self.assert_rows([("refused" if refusal else "allowed", reason)])

    def test_the_wrappers_switch_and_the_checks_own_switch_turn_it_off(self):
        args = {"number": 5, "body": CLEAN}
        self.assertEqual(self.call("claude", "pull_request_respond", args, T3_TEXT_HEADER_OFF="a wrong refusal"), [None])
        self.assert_rows([("off", "a wrong refusal")])
        self.switch("off")
        self.assertEqual(self.call("claude", "pull_request_respond", args), [None])
        self.assert_rows([("allowed", "switched-off")])
        self.assertIn("t3-text-leak", self.call("claude", "pull_request_respond", {"number": 5, "body": KEY})[0])

    def test_a_check_that_breaks_stops_only_the_three_comment_tools(self):
        def the_lib():
            shutil.rmtree(self.lib)
            return "the gh wrapper is missing (apply the dotfiles)"

        def the_header_form():
            (self.lib / "gh_agent_header.py").write_text("def broken(:\n")
            return "SyntaxError"

        def the_check():
            (self.hooks / "t3_text_header.py").unlink()
            return "ModuleNotFoundError"
        for damage in (the_header_form, the_lib, the_check):
            why = damage()
            for tool in ("pull_request_respond", "pull_request_review", "comment_on_issue"):
                with self.subTest(damage=damage.__name__, tool=tool):
                    (refusal,) = self.call("claude", tool, {"url": self.GITHUB, "body": self.HEADED})
                    self.assertIn("because the check broke: " + why, refusal)
                    self.assert_rows([("failed", why)])
            for tool in ("pull_request_create", "pull_request_update", "create_issue"):
                self.assertEqual(self.call("claude", tool, TOOL_FIELDS[tool][0]), [None])
            for tool, args in NO_TEXT:
                self.assertEqual(self.call("claude", tool, args), [None])
        self.assertEqual(self.policy_rows(), [])

    def test_the_wrappers_switch_works_when_the_check_or_the_wrapper_is_gone(self):
        args = {"number": 5, "body": CLEAN}
        self.switch("off")
        for gone in (self.hooks / "t3_text_header.py", self.lib / "gh_agent_header.py"):
            gone.unlink()
            self.assertEqual(self.call("claude", "pull_request_respond", args), [None])
            self.assert_rows([("allowed", "switched-off")])
        self.switch("on")
        self.assertIn("because the check broke", self.call("claude", "pull_request_respond", args)[0])

    def test_a_log_that_cannot_be_written_changes_no_answer(self):
        state = self.home / ".local/state/gh-wrapper"
        state.parent.mkdir(parents=True)
        state.write_text("a file where the folder belongs")
        self.assertEqual(self.call("claude", "pull_request_respond", {"body": self.HEADED}), [None])
        self.assertIn("does not start with", self.call("claude", "pull_request_respond", {"body": CLEAN})[0])


# A stand-in for GitHub that writes down each post: the words of the command, with the text of a file in place of its name. pr-open and issue-open post through it too.
POSTING_GH = """#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
if ".private" in args:
    print("false")
elif args[:2] == ["repo", "view"]:
    print("main")
elif len(args) >= 4 and args[1] == "view" and args[-2:] == ["--json", "url"]:
    kind = "issues" if args[0] == "issue" else "pull"
    print(json.dumps({"url": "https://github.com/acme/public/%s/%s" % (kind, args[2])}))
elif args[:3] == ["issue", "view", "1"] and args[-2:] == ["--json", "state,url"]:
    print(json.dumps({"state": "OPEN", "url": "https://github.com/acme/public/issues/1"}))
elif args[-2:] == ["--jq", '.state + " " + (.merged | tostring) + " " + .head.sha']:
    print("open false abc")
else:
    words = [open(w).read() if before == "--body-file" else "body=" + open(w[6:]).read() if w.startswith("body=@") else w for before, w in zip([""] + args, args)]
    with open(os.path.join(os.environ["HOME"], "posts"), "a") as f:
        f.write(json.dumps(words) + "\\n")
    print("https://github.com/acme/public/%s/5" % ("issues" if args[0] == "issue" else "pull"))
"""


class Retry(Gate):
    """The command a refusal gives for a false hit is taken from the refusal, filled in, and run through the real shell hook, the real gh wrapper, the real pr-open or issue-open, the real checker
    and, for a pull request, the real Plane gate of pr-body-check. The tracker is a stand-in that has one item, ABC-7."""

    WORD = "AsiaPacificTimeZones".upper()  # not a key; it is as long as an AWS key id and all capitals
    HEAD = "> [!NOTE]\n> 🤖 Agent-assisted reply for @octo\n\n"
    TITLE, TEXT, OTHER = "Rename " + WORD, "Why " + WORD + " is renamed.", "The description as it is now."
    PLANE = "\n\nPlane: ABC-7\n"
    PR_LINK = "Refs #1\n\n"
    LOG = "kgate: step 2 is slow."  # a pattern looks for this at the start of a line
    PLACE = "b.py line 9\n"

    def setUp(self):
        super().setUp()
        self.remote("https://github.com/acme/public.git")
        git = lambda *a: subprocess.run(["git", "-C", str(self.work), "-c", "user.name=a", "-c", "user.email=a@example.test", *a], check=True, capture_output=True)
        subprocess.run(["git", "init", "-q", "--bare", str(self.home / "remote.git")], check=True)
        git("config", "url.%s.pushInsteadOf" % (self.home / "remote.git"), "https://github.com/acme/public.git")
        git("checkout", "-q", "-b", "main")
        git("commit", "-q", "--allow-empty", "-m", "base")
        git("update-ref", "refs/remotes/origin/main", "HEAD")
        git("checkout", "-q", "-b", "topic")
        git("commit", "-q", "--allow-empty", "-m", "topic")
        for name, text in (("gh", POSTING_GH),
                           ("plane-item", '#!/bin/sh\n[ "$*" = "exists ABC-7" ]\n'),
                           ("pr-body-check", '#!/bin/sh\npython3 "%s" gate "$@"\n' % (HOOKS / "pr_plane_key.py"))):  # the step of the real one that reads a body
            (self.home / "bin" / name).write_text(text)
            (self.home / "bin" / name).chmod(0o755)
        wbase = self.home / ".local/share/gh-wrapper"
        (wbase / "bin").mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / "scripts/gh-wrapper", wbase / "bin/gh")
        (wbase / "bin/gh").chmod(0o755)
        shutil.copytree(ROOT / "scripts/gh-wrapper-lib", wbase / "lib", dirs_exist_ok=True)
        (wbase / "lib/gh_policy.py").write_text((wbase / "lib/gh_policy.py").read_text().replace('"issue create": "issue-form", "issue new": "issue-form", ', ""))
        (self.home / ".config/gh-wrapper").mkdir(parents=True, exist_ok=True)
        (self.home / ".config/gh-wrapper/policy").write_text("on\n")
        shutil.copy(bin_render.script("pr-open", "personal"), self.home / "bin/pr-open")
        shutil.copy(bin_render.script("issue-open", "personal"), self.home / "bin/issue-open")
        shutil.copy(self.checker, self.home / "bin/public-text-check")
        self.rules = self.home / "shell-hooks"
        shutil.copytree(hooks_render.hooks_dir("personal"), self.rules)
        (self.rules / "profile").write_text("personal\n")
        (self.rules / "container").write_text("true\n")  # with a claims command, so that the rule for a new issue is on
        (self.home / "coordinator/src/claims").mkdir(parents=True)
        (self.home / "coordinator/src/claims/cli.ts").write_text("")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("T3_TEXT_", "PUBLIC_TEXT_", "XDG_", "AGENT_HARNESS_", "GH_", "LAND_"))}
        self.env.update(HOME=str(self.home), CLAUDECODE="1", PATH="%s:%s:%s" % (wbase / "bin", self.home / "bin", os.environ["PATH"]),
                        AGENT_HARNESS_COORDINATOR_REPO=str(self.home / "coordinator"), PR_BODY_CHECK_PLANE_ITEM=str(self.home / "bin/plane-item"))

    def shell_refusal(self, command):
        payload = json.dumps({"tool_name": "Bash", "cwd": str(self.work), "tool_input": {"command": command}})
        done = subprocess.run([sys.executable, str(self.rules / "refuse_pattern_kill.py")], input=payload, capture_output=True, text=True, env=self.env, cwd=self.work, timeout=60)
        self.assertIn(done.returncode, (0, 2), done.stderr)
        return done.stderr if done.returncode == 2 else None

    def lines(self, path):
        return [json.loads(line) for line in (self.home / path).read_text().splitlines()] if (self.home / path).exists() else []

    def command_for(self, tool, args, text, title=None, more=""):
        """Send the call, take the command from its refusal, fill it in."""
        for path in ("posts", ".local/state/public-text-check/log.jsonl"):
            (self.home / path).unlink(missing_ok=True)
        (self.refusal,) = self.call("claude", tool, args)
        commands = re.findall(r"^  (PUBLIC_TEXT_SKIP=.+)$", self.refusal, re.M)
        self.assertEqual(len(commands), 1, "the refusal gives no command: " + self.refusal)
        (self.home / "text").write_text(text)
        command = commands[0] + more
        for word, value in (("N", "5"), ("F", str(self.home / "text")), ("T", "'%s'" % title)):
            command = re.sub(r"(?<![\w-])%s(?!\w)" % word, lambda _: value, command)
        self.assertIsNone(self.shell_refusal(command), command)
        self.assertEqual(self.lines("posts"), [])
        return command

    def run_command(self, command):
        return subprocess.run(["sh", "-c", command], capture_output=True, text=True, env=self.env, cwd=self.work, timeout=60)

    def retry(self, *call):
        """Run the command for a refused call. Returns the words of the one post."""
        command = self.command_for(*call)
        done = self.run_command(command)
        self.assertEqual(done.returncode, 0, command + done.stderr)
        self.assertEqual([r["outcome"] for r in self.lines(".local/state/public-text-check/log.jsonl")], ["refused", "skipped"])  # the T3 call, then the retry
        (post,) = self.lines("posts")
        return post

    def test_a_pull_request_and_an_issue(self):
        body = self.PR_LINK + self.TEXT + self.PLANE
        post = self.retry("pull_request_create", {"title": self.TITLE, "body": self.TEXT, "draft": True, "base": "main"}, body, self.TITLE, " --base main --draft")
        self.assertIn("with --base and --draft added if the call had them", self.refusal)
        self.assertEqual(post, ["pr", "create", "--repo", "acme/public", "--base", "main", "--head", "topic", "--title", self.TITLE, "--body-file", body, "--draft"])
        for args in ({"title": self.TITLE}, {"title": self.TITLE, "body": self.TEXT}):
            post = self.retry("create_issue", {**args, "labels": ["bug"]}, args.get("body", self.OTHER), self.TITLE, " --label bug")
            self.assertEqual(post, ["issue", "create", "--repo", "acme/public", "--title", self.TITLE, "--body-file", args.get("body", self.OTHER), "--label", "bug"])

    def test_an_edit_of_the_title_the_body_or_both(self):
        for args in ({"title": self.TITLE}, {"body": self.TEXT}, {"title": self.TITLE, "body": self.TEXT}):
            title, body = args.get("title", "The title as it is"), args.get("body", self.OTHER) + self.PLANE
            post = self.retry("pull_request_update", {"number": 5, **args}, body, title)
            self.assertEqual(post[:4] + [w for w in post if w.startswith(("body=", "title="))], ["api", "-X", "PATCH", "repos/acme/public/pulls/5", "body=" + body, "title=" + title])

    def test_a_body_without_a_plane_line_is_refused_and_the_same_command_passes_once_it_is_added(self):
        more = "The command can ask for more in the text, such as a `Plane:` line for a pull request or the agent-written header for a comment: add it and run it again."
        for tool, args, flags in (("pull_request_create", {}, " --base main"), ("pull_request_update", {"number": 5}, "")):
            with self.subTest(tool=tool):
                command = self.command_for(tool, {**args, "title": self.TITLE, "body": self.TEXT}, self.PR_LINK + self.TEXT, self.TITLE, flags)
                self.assertIn(more, self.refusal)
                done = self.run_command(command)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("the PR body has no `Plane: PROJ-N` line", done.stderr)
                self.assertEqual(self.lines("posts"), [])
                (self.home / "text").write_text(self.PR_LINK + self.TEXT + self.PLANE)
                done = self.run_command(command)
                self.assertEqual((done.returncode, len(self.lines("posts"))), (0, 1), done.stderr)
        self.assertIn(more, self.call("claude", "create_issue", {"title": self.TITLE})[0])

    def test_a_comment_a_thread_reply_and_a_review_go_out_as_one_comment_and_the_rest_passes_without_the_text(self):
        fine = {"path": "a.py", "line": 7, "body": CLEAN}
        blocked = {"path": "b.py", "line": 9, "body": self.TEXT}
        for tool, args, text, rest in (
                ("pull_request_respond", {"body": self.TEXT}, self.HEAD + self.TEXT, None),
                ("pull_request_respond", {"reviewThreadId": "t", "resolved": True, "body": self.TEXT}, self.HEAD + self.PLACE + self.TEXT, {"reviewThreadId": "t", "resolved": True}),
                ("pull_request_review", {"verdict": "approve", "expectedHeadSha": "abc", "body": self.TEXT}, self.HEAD + self.TEXT, {"verdict": "approve", "expectedHeadSha": "abc"}),
                ("pull_request_review", {"verdict": "request-changes", "body": self.TEXT}, self.HEAD + self.TEXT, {"verdict": "request-changes", "body": self.HEAD + "See my comment."}),
                ("pull_request_review", {"verdict": "comment", "body": self.HEAD + CLEAN, "comments": [fine, blocked]}, self.HEAD + self.PLACE + self.TEXT, {"verdict": "comment", "body": self.HEAD + CLEAN, "comments": [fine]}),
                ("pull_request_review", {"verdict": "approve", "comments": [{**blocked, "body": self.LOG}]}, self.HEAD + self.PLACE + self.LOG, {"verdict": "approve"}),
                ("comment_on_issue", {"key": "#5", "body": self.TEXT}, self.HEAD + self.TEXT, None)):
            with self.subTest(tool=tool, args=args):
                kind = "issue" if tool == "comment_on_issue" else "pr"
                self.assertEqual(self.retry(tool, args, text), [kind, "comment", "5", "--repo", "acme/public", "--body-file", text])
                self.assertIn("the agent-written header for a comment", self.refusal)
                self.assertEqual("put its file and line on a line of their own above the text, which stays as it was" in self.refusal, kind == "pr")
                if rest:
                    self.assertRegex(self.refusal, "again without the (blocked )?text")
                    self.assertIsNone(self.call("claude", tool, rest)[0])

    def test_a_comment_without_a_skip_is_refused_by_the_gh_wrapper_and_with_a_skip_passes_and_logs(self):
        (self.home / "text").write_text(self.HEAD + self.TEXT)
        for command in ("gh pr comment 5", "gh issue comment 5", "gh pr review 5 --comment"):
            full = "%s --repo acme/public --body-file %s" % (command, self.home / "text")
            self.assertIsNone(self.shell_refusal(full))
            self.assertEqual(self.run_command(full).returncode, 1)
            self.assertEqual(self.run_command('PUBLIC_TEXT_SKIP="reason" ' + full).returncode, 0)

    def test_where_no_way_is_logged_the_refusal_says_so_and_what_to_do(self):
        no_way = ' has no logged way past: say it in other words, or ask a person to start the harness with T3_TEXT_LEAK_OFF="reason".'
        (private,) = self.call("claude", "pull_request_create", {"title": self.TITLE, "body": self.TEXT, "private": True})
        self.assertIn("a private pull request" + no_way, private)
        self.assertNotIn("PUBLIC_TEXT_SKIP", private)
        self.assertIn("The title or body of a closed or merged pull request" + no_way, self.call("claude", "pull_request_update", {"title": self.TITLE})[0])
        for tool, args in (("create_issue", {"projectId": "x", "title": self.TITLE}), ("comment_on_issue", {"key": "ABC-7", "body": self.TEXT}), ("pull_request_respond", {"environmentId": "x", "body": self.TEXT})):
            (refusal,) = self.call("claude", tool, args)
            self.assertIn("text for any place but GitHub" + no_way, refusal)
            self.assertIn("--repo OWNER/REPO ", refusal)


class Repository(Gate):
    """Which repository the text is for decides whether it is read: only one that GitHub says is private is not."""

    def assert_repo(self, slug, tool="pull_request_respond", **args):
        refusal = self.call("claude", tool, {"body": KEY, **args})[0]
        self.assertEqual(refusal is None, slug == "acme/private", args)
        self.assertEqual(self.rows()[-1]["repo"], slug)
        self.assertEqual((self.home / "gh-asked").read_text().splitlines()[-1], "repos/" + slug)

    def test_the_call_names_it(self):
        self.remote("https://github.com/acme/public.git")
        self.assert_repo("acme/private", repository="acme/private")
        self.assert_repo("acme/private", repository="https://github.com/acme/private")
        self.assert_repo("acme/private", "comment_on_issue", url="https://github.com/acme/private/issues/7")
        self.assert_repo("acme/private", "comment_on_issue", key="acme/private#7")

    def test_an_argument_the_tool_does_not_have_says_nothing(self):
        self.remote("https://github.com/acme/public.git")
        for tool, extra in (("pull_request_create", ("repository", "url", "scope", "key")), ("pull_request_respond", ("url", "scope", "key")),
                            ("create_issue", ("repository", "url", "key")), ("comment_on_issue", ("repository", "scope"))):
            self.assert_repo("acme/public", tool, **dict.fromkeys(extra, "acme/private"))
        self.assert_repo("acme/private", "create_issue", scope="acme/private")

    def test_else_the_remote_of_the_working_folder(self):
        for url in ("https://github.com/acme/private.git", "git@github.com:acme/private.git", "ssh://git@github.com/acme/private", "https://user@github.com/acme/private/"):
            self.remote(url)
            self.assert_repo("acme/private")
        self.assert_repo("acme/private", "comment_on_issue", key="#7")

    def test_what_cannot_be_told_is_checked_as_public(self):
        unknown = "unknown.invalid/unknown"
        self.assert_repo(unknown)  # no git repository
        for url in ("https://git.example.test/acme/private.git", "https://notgithub.com/acme/private", "acme/private"):
            self.remote(url)
            self.assert_repo(unknown)
        self.remote("https://github.com/acme/private.git")
        self.assert_repo(unknown, environmentId="another-machine")
        self.assert_repo(unknown, "create_issue", projectId="another-project")
        self.assert_repo(unknown, "comment_on_issue", key="ABC-7")
        self.assert_repo(unknown, "comment_on_issue", url="https://tracker.example.test/acme/private")


class Functions(unittest.TestCase):
    """The functions of the gate and the leak check, called directly: one table each. Everything they write goes to a scratch folder."""

    TOOLS = ("pull_request_create", "pull_request_update", "pull_request_respond", "pull_request_review", "create_issue", "comment_on_issue")
    UNKNOWN = "unknown.invalid/unknown"
    NOT_TEXT, NOT_COMMENTS, NOT_JSON = "a text field does not hold text", "comments is not a list of comments", "the hook payload is not a complete JSON tool call"

    def test_inherited_models_keep_parent_options_and_change_only_the_child(self):
        parent = {"model": "claude-opus-5-5", "instanceId": "claudeAgent", "options": [{"id": "effort", "value": "high"}, {"id": "other", "value": True}]}
        seats = {"personal_efforts": {"opus": "low"}, "catalogs": {"claudeAgent": {parent["model"]: [{"id": "effort", "options": [{"id": "low"}]}]}}}
        for tool, args, expected in [
            ("t3_thread_launch", {}, {"modelSelection": {**parent, "options": {"effort": "low", "other": True}}}),
            ("delegate_task", {}, {"target": {"options": {"effort": "low"}}}),
            ("Agent", {"effort": "high"}, {"effort": "low"}),
            ("create_threads", {"threads": [{}, {"target": {"options": {"effort": "high"}}}]},
             {"threads": [{"target": {"options": {"effort": "low"}}}] * 2}),
        ]:
            call = self.gate.Call("claude", tool, [], args, None)
            for i, (row, field) in enumerate(self.gate.assignment_targets(call)):
                self.gate.apply_assignment(row, field, parent, seats, {"changes": []}, i)
            self.assertEqual(args, expected)
            self.assertEqual(parent["options"][0]["value"], "high")

    def test_model_only_inherits_driver_and_linked_options(self):
        model = "claude-opus-5-5"
        for driver, key in [("antigravity", "thought_level"), ("pi", "thinking"), ("codex", "reasoningEffort")]:
            seats = {"personal_efforts": {"opus": "low"}, "catalogs": {driver: {model: [{"id": key, "options": [{"id": "low"}]}]}}}
            parent = {"model": model, "instanceId": driver, "options": [{"id": "contextWindow", "value": "1m"}]}
            for linked, supplied, expected in [
                (False, {"options": {key: "high"}}, {key: "low"}),
                (True, {}, {"contextWindow": "1m", key: "low"}),
                (True, {"options": {key: "high"}}, {key: "low"}),
                (True, {"options": {}}, {key: "low"}),
            ]:
                row = {"target": {"model": model, **supplied}}
                self.gate.apply_assignment(row, "target", parent, seats, {"changes": []}, 0, linked)
                self.assertEqual(row["target"], {"model": model, "options": expected})
            restricted = {**parent, "options": [{"id": "_t3/session-mode", "value": "plan"}]}
            row = {"target": {"model": model}}
            self.gate.apply_assignment(row, "target", restricted, seats, {"changes": []}, 0, True)
            self.assertEqual(row, {"target": {"model": model}})
            for clear in ([], {}):
                row = {"target": {"model": model, "options": clear}}
                record = {"changes": []}
                self.gate.apply_assignment(row, "target", parent, seats, record, 0)
                self.assertEqual(row["target"]["options"], type(clear)())
                self.assertEqual(record, {"changes": [], "cleared_options": [0]})

    def test_cursor_uses_the_selected_models_supported_option(self):
        for model, key, level in [("claude-opus-5-5", "effort", "low"), ("claude-opus-5-6", "reasoning_effort", "low"),
                                  ("gemini-4-neon", "reasoning_effort", "medium"), ("gpt-6.3-astra", "reasoning", "medium")]:
            seats = {"personal_efforts": {"opus": "low", "neon": "medium", "astra": "medium"},
                     "catalogs": {"cursor": {model: [{"id": key, "options": [{"id": level}]}]}}}
            for options in ({}, {"options": {key: "high"}}):
                row = {"target": {"providerInstanceId": "cursor", "model": model, **options}}
                self.gate.apply_assignment(row, "target", {}, seats, {"changes": []}, 0)
                self.assertEqual(row["target"]["options"], {key: level})
            seats["catalogs"]["cursor"][model][0]["options"] = [{"id": "high"}]
            self.assertIsNone(self.gate.assignment_level(row["target"], False, seats))

    def test_assignment_level_uses_selected_driver_and_policy(self):
        seats = {"personal_efforts": {"opus": "low"}, "catalogs": {"antigravity": {"claude-opus-5-5": [{"id": "thought_level", "options": [{"id": "low"}]}]}}}
        target = {"driverKind": "antigravity", "providerInstanceId": "custom", "model": "claude-opus-5-5"}
        self.assertEqual(self.gate.assignment_level(target, False, seats), ("thought_level", "low"))
        self.assertIsNone(self.gate.assignment_level({**target, "model": "claude-sonnet-5-5"}, False, seats))

    def test_launch_gate_is_owned_by_lead_next_not_t3_text_gate(self):
        self.assertFalse(hasattr(self.gate, "start_reason"))

    @classmethod
    def setUpClass(cls):
        """Load the files as the hook does: under the names they import each other by. The import path and the loaded modules are put back afterwards."""
        for name, value in (("path", list(sys.path)), ("dont_write_bytecode", sys.dont_write_bytecode)):
            cls.addClassCleanup(setattr, sys, name, value)
        sys.dont_write_bytecode = True
        for name, file in (("vouch_adapter", "executable_vouch_adapter.py"), ("t3_text_gate", "t3_text_gate.py"), ("t3_text_leak", "t3_text_leak.py"), ("t3_text_header", "t3_text_header.py")):
            spec = importlib.util.spec_from_file_location(name, HOOKS / file)
            cls.addClassCleanup(sys.modules.pop, name, None)
            sys.modules[name] = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(sys.modules[name])
        installed_names = tempfile.TemporaryDirectory()  # the adapter reads this file by its installed name
        cls.addClassCleanup(installed_names.cleanup)
        shutil.copy(HOOKS / "antigravity_payload.py", Path(installed_names.name) / "antigravity_payload.py")
        sys.modules["vouch_adapter"].HERE = installed_names.name
        cls.gate, cls.leak, cls.header = (sys.modules["t3_text_" + name] for name in ("gate", "leak", "header"))

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.log = self.home / "guard.jsonl"
        env = {k: v for k, v in os.environ.items() if not k.startswith(("T3_TEXT_", "PUBLIC_TEXT_", "XDG_", "GIT_"))}
        env.update(HOME=str(self.home), XDG_CONFIG_HOME=str(self.home / ".config"), AGENT_HARNESS_GUARD_LOG=str(self.log))
        self.addCleanup(self.set_environment, dict(os.environ))
        self.set_environment(env)

    @staticmethod
    def set_environment(env):
        os.environ.clear()
        os.environ.update(env)

    def a_call(self, tool, args=None, texts=(), cwd=None):
        return self.gate.Call("claude", tool, list(texts), args or {}, cwd)

    def assert_outcome(self, want, function, *args):
        """WANT is the value FUNCTION returns, or the words of the ValueError it raises."""
        if not isinstance(want, str):
            return self.assertEqual(function(*args), want)
        with self.assertRaises(ValueError) as raised:
            function(*args)
        self.assertEqual(str(raised.exception), want)

    def test_find_texts(self):
        table = [
            ("pull_request_create", {"title": "t"}, [("title", "t")]),
            ("pull_request_create", {"body": "b"}, [("body", "b")]),
            ("pull_request_create", {"title": "t", "body": "b", "base": "main", "draft": True}, [("title", "t"), ("body", "b")]),
            ("pull_request_update", {"number": 5, "title": "t"}, [("title", "t")]),
            ("pull_request_update", {"number": 5, "body": "b"}, [("body", "b")]),
            ("pull_request_respond", {"body": "b", "resolved": True}, [("body", "b")]),
            ("pull_request_review", {"verdict": "comment", "body": "b"}, [("body", "b")]),
            ("pull_request_review", {"comments": [{"path": "a", "line": 1, "body": "c"}]}, [("comments[0].body", "c")]),
            ("pull_request_review", {"body": "b", "comments": [{"body": "c"}, {"path": "a"}, {"body": ""}, {"body": "d"}]},
             [("body", "b"), ("comments[0].body", "c"), ("comments[3].body", "d")]),
            ("create_issue", {"title": "t"}, [("title", "t")]),
            ("create_issue", {"body": "b"}, [("body", "b")]),
            ("comment_on_issue", {"key": "#5", "body": "b"}, [("body", "b")]),
            # empty and missing
            *((tool, args, []) for tool in self.TOOLS for args in ({}, {"title": "", "body": "", "comments": []}, {"title": None, "body": None, "comments": None})),
            # a field that is not a text field of this tool
            ("pull_request_respond", {"title": "t", "comments": [{"body": "c"}]}, []),
            ("create_issue", {"comments": [{"body": "c"}]}, []),
            # not text
            ("pull_request_create", {"title": 7, "body": "b"}, self.NOT_TEXT),
            ("pull_request_update", {"title": "t", "body": ["b"]}, self.NOT_TEXT),
            ("pull_request_respond", {"body": {"text": "b"}}, self.NOT_TEXT),
            ("create_issue", {"title": False}, self.NOT_TEXT),
            ("comment_on_issue", {"body": 0}, self.NOT_TEXT),
            ("pull_request_review", {"comments": [{"body": "c"}, {"body": 7}]}, self.NOT_TEXT),
            # not a list of comments
            *(("pull_request_review", {"body": "b", "comments": comments}, self.NOT_COMMENTS) for comments in ("text", '[{"body": "c"}]', {"body": "c"}, 7, ["text"], [{"body": "c"}, None])),
        ]
        for tool, args, want in table:
            with self.subTest(tool=tool, args=args):
                self.assert_outcome(want, self.gate.find_texts, tool, args)

    def test_read_call(self):
        def dynamic(server, tool, arguments):
            return {"namespace": server, "toolName": tool, "arguments": arguments}
        args = {"number": 5, "body": "b"}
        names = [(harness, server % tool, args, tool) for harness in ("claude", "codex", "pi") for server in ("mcp__t3-code__%s", "mcp__t3_code__%s") for tool in self.TOOLS]
        names += [("cursor", "MCP:" + tool, args, tool) for tool in self.TOOLS]
        names += [("antigravity", name, tool_input, tool) for tool in self.TOOLS for name, tool_input in shell_names("antigravity", tool, args)]
        names += [("cursor", "CallDynamicTool", dynamic(server, tool, form), tool) for server in ("t3-code", "t3_code") for form in (args, json.dumps(args)) for tool in self.TOOLS]
        for harness, name, tool_input, tool in names:
            for cwd in ("/work", None):
                with self.subTest(harness=harness, name=name, tool_input=tool_input, cwd=cwd):
                    raw = json.dumps({key: value for key, value in payload_of(harness, name, tool_input, cwd).items() if value is not None})
                    self.assertEqual(self.gate.read_call(harness, raw), self.gate.Call(harness, tool, [("body", "b")], args, cwd))

        def payload(name, tool_input):
            return json.dumps({"tool_name": name, "tool_input": tool_input})
        mine = "mcp__t3-code__comment_on_issue"
        table = []
        for harness in ("claude", "codex", "pi"):
            table += [(harness, payload(*call), None) for call in (
                ("mcp__github__create_issue", {"title": "t"}), ("mcp__t3-codes__create_issue", {"title": "t"}), ("create_issue", {"title": "t"}),  # another server, or none
                ("mcp__t3-code__t3_thread_send", {"message": "m", "body": "b"}), ("mcp__t3-code__create_issues", {"title": "t"}), ("Bash", {"command": "echo create_issue t3-code"}),  # another tool
                (mine, {"key": "#5"}), (mine, {"key": "#5", "body": ""}), ("mcp__t3-code__pull_request_respond", {"resolved": True}))]  # no text
        table += [("cursor", payload(*call), None) for call in (
            ("MCP:t3_thread_send", {"body": "b"}), ("Shell", {"command": "echo MCP:create_issue"}), ("Read", {"path": "a"}), ("CallDynamicTool", dynamic("github", "create_issue", args)),
            ("CallDynamicTool", dynamic("t3-code", "t3_thread_send", args)), ("CallDynamicTool", dynamic("x", "y", "{")), ("MCP:comment_on_issue", {"key": "#5"}),
            ("CallDynamicTool", {"namespace": "t3-code", "toolName": "pull_request_respond"}))]
        def agy(name, tool_input):
            return json.dumps(payload_of("antigravity", name, tool_input, "/work"))
        table += [("antigravity", agy(*call), None) for call in (
            ("mcp_t3-code_t3_thread_send", {"body": "b"}), ("mcp_t3-code_tool_call", {"name": "t3_thread_send", "arguments": args}), ("mcp_github_create_issue", args),
            ("call_mcp_tool", {"ServerName": "github", "ToolName": "create_issue", "Arguments": args}), ("run_command", {"CommandLine": "echo create_issue t3-code"}),
            ("mcp_t3-code_comment_on_issue", {"key": "#5"}))]
        table += [("antigravity", agy("mcp_t3-code_comment_on_issue", {"body": ["SECRET"]}), self.NOT_TEXT), ("antigravity", agy("mcp_t3-code_comment_on_issue", "SECRET"), self.NOT_JSON),
                  ("antigravity", agy("mcp_t3-code_tool_call", {"name": "comment_on_issue", "arguments": '{"body": "SECRET'}), self.NOT_JSON)]
        for harness in ("claude", "codex", "cursor", "pi"):
            table += [(harness, raw, None) for raw in ("", "not json", '{"tool_name": "mcp__github__create_issue", "tool_input": {"title": "t')]  # unreadable, but not a call to T3
            table += [(harness, raw, self.NOT_JSON) for raw in (
                '{"tool_name": "%s", "tool_input": {"body": "SECRET' % mine, '{"tool_name": "MCP:comment_on_issue", "tool_input": {"body": "SECRET',
                '{"tool_name": "%s"}' % mine, payload(mine, "SECRET"), json.dumps([mine]), '{"tool_name": "%s", "tool_input": {"body": NaN}}' % mine,
                '{"tool_name": "%s", "tool_input": %s' % (mine, "[" * 200000))]
        table += [(harness, payload(mine, {"body": ["SECRET"]}), self.NOT_TEXT) for harness in ("claude", "codex", "pi")]
        table += [("claude", payload("mcp__t3_code__pull_request_review", {"comments": '[{"body": "SECRET"}]'}), self.NOT_COMMENTS),
                  ("cursor", payload("MCP:comment_on_issue", {"body": ["SECRET"]}), self.NOT_TEXT),
                  ("cursor", payload("CallDynamicTool", dynamic("t3-code", "comment_on_issue", '{"body": "SECRET')), self.NOT_JSON),
                  ("cursor", payload("CallDynamicTool", dynamic("t3-code", "comment_on_issue", ["SECRET"])), self.NOT_JSON)]
        for harness, raw, want in table:
            with self.subTest(harness=harness, raw=raw[:200]):
                self.assert_outcome(want, self.gate.read_call, harness, raw)

    ADDRESSES = [
        ("https://github.com/acme/private", "acme/private"), ("https://github.com/acme/private.git", "acme/private"), ("http://github.com/acme/private", "acme/private"),
        ("https://user@github.com/acme/private/", "acme/private"), ("git@github.com:acme/private.git", "acme/private"), ("ssh://git@github.com/acme/private", "acme/private"),
        ("github.com/acme/private", "acme/private"), ("https://github.com/acme/app.v2.git\n", "acme/app.v2"), ("https://git.example.test/acme/private.git", UNKNOWN),
        ("https://notgithub.com/acme/private", UNKNOWN), ("https://github.com.example.test/acme/private", UNKNOWN), ("https://github.com@example.test/acme/private", UNKNOWN),
        ("https://example.test/github.com/acme/private", UNKNOWN), ("https://github.com/acme", UNKNOWN), ("../acme/private", UNKNOWN)]

    def test_tracker(self):
        table = [("other", {"url": Header.JIRA}), ("other", {"url": "gitlab.com/acme/app/-/issues/5"}), ("other", {"url": "https://github.example.com/acme/app/issues/5"}),
                 ("other", {"key": "OPS-5"}), ("other", {"url": Header.JIRA, "key": "#5"}), ("github", {"url": Header.GITHUB}), ("github", {"url": "github.com/acme/public/issues/5"}),
                 ("github", {"url": "https://GitHub.com/acme/public/issues/5", "key": "OPS-5"}), (None, {"key": "#5"}), (None, {"key": "acme/public#5"}),
                 (None, {"key": "5", "projectId": "p"}), (None, {}), (None, {"url": "  "}), (None, {"url": "https://["}), (None, {"url": 7})]
        for want, args in table:
            with self.subTest(args=args):
                self.assertEqual(self.header.tracker(args), want)

    def test_slug_of(self):
        for address, want in self.ADDRESSES + [
                ("acme/private", "acme/private"), ("acme/private#7", "acme/private"), (" acme/private ", "acme/private"), ("https://github.com/acme/private/issues/7", "acme/private"),
                ("https://github.com/acme/private/pull/7/files", "acme/private"), ("https://tracker.example.test/acme/private", self.UNKNOWN), ("ABC-7", self.UNKNOWN), ("#7", self.UNKNOWN),
                ("acme", self.UNKNOWN), ("acme/private/more", self.UNKNOWN), ("", self.UNKNOWN)]:
            with self.subTest(address=address):
                self.assertEqual(self.leak.slug_of(address), want)

    def test_repo_of(self):
        plain, work = self.home / "plain", self.home / "work"
        plain.mkdir()
        subprocess.run(["git", "init", "-q", str(work)], check=True)
        self.assertEqual(self.leak.repo_of(self.a_call("create_issue", cwd=str(plain))), self.UNKNOWN)  # no git repository
        self.assertEqual(self.leak.repo_of(self.a_call("create_issue", cwd=str(work))), self.UNKNOWN)  # no remote
        for address, want in self.ADDRESSES + [("acme/private", self.UNKNOWN)]:  # as a remote, a bare OWNER/REPO is a folder
            with self.subTest(remote=address):
                subprocess.run(["git", "-C", str(work), "config", "remote.origin.url", address.strip()], check=True)
                self.assertEqual(self.leak.repo_of(self.a_call("pull_request_respond", cwd=str(work))), want)

        subprocess.run(["git", "-C", str(work), "config", "remote.origin.url", "https://github.com/acme/public.git"], check=True)
        private, public, unknown, link = "acme/private", "acme/public", self.UNKNOWN, "https://github.com/acme/private/issues/7"
        pull_request = ("pull_request_update", "pull_request_respond", "pull_request_review")
        table = [
            *((tool, {}, public) for tool in self.TOOLS),
            # what the call names
            *((tool, {"repository": address}, private) for tool in pull_request for address in (private, "https://github.com/acme/private")),
            ("create_issue", {"scope": private}, private), ("comment_on_issue", {"url": link}, private), ("comment_on_issue", {"key": "acme/private#7"}, private),
            ("comment_on_issue", {"url": link, "key": "acme/other#7"}, private), ("pull_request_respond", {"repository": private, "environmentId": "e"}, private),
            ("comment_on_issue", {"key": "ABC-7"}, unknown), ("comment_on_issue", {"url": "https://tracker.example.test/acme/private"}, unknown),
            # a number, a blank or no text names nothing
            ("comment_on_issue", {"key": "#7"}, public), ("comment_on_issue", {"key": "7"}, public), ("comment_on_issue", {"key": 7}, public),
            ("pull_request_respond", {"repository": "  "}, public), ("pull_request_respond", {"repository": 7}, public),
            # an argument the tool does not have
            *(("pull_request_create", {name: private}, public) for name in ("repository", "url", "scope", "key", "projectId")),
            *((tool, {name: private}, public) for tool in pull_request for name in ("url", "scope", "key", "projectId")),
            *(("create_issue", {name: private}, public) for name in ("repository", "url", "key", "environmentId")),
            *(("comment_on_issue", {name: private}, public) for name in ("repository", "scope", "environmentId")),
            # another machine or project
            *((tool, {"environmentId": "e"}, unknown) for tool in ("pull_request_create", *pull_request)), *((tool, {"projectId": "p"}, unknown) for tool in ("create_issue", "comment_on_issue")),
            ("comment_on_issue", {"key": "#7", "projectId": "p"}, unknown)]
        for tool, args, want in table:
            with self.subTest(tool=tool, args=args):
                self.assertEqual(self.leak.repo_of(self.a_call(tool, args, cwd=str(work))), want)
        # git is missing, fails, or does not finish (this one takes the 5 s of the time limit). The last two do print an address, which must not count.
        os.environ["PATH"] = str(self.home / "bin")
        (self.home / "bin").mkdir()
        # real-clock: git must outlast the five-second subprocess timeout yet exit if the timeout is removed
        for git in (None, "exit 1", "exec /bin/sleep 8"):
            with self.subTest(git=git):
                if git:
                    (self.home / "bin/git").write_text("#!/bin/sh\necho https://github.com/acme/public.git\n%s\n" % git)
                    (self.home / "bin/git").chmod(0o755)
                self.assertEqual(self.leak.repo_of(self.a_call("create_issue", cwd=str(work))), unknown)

    def test_way_past(self):
        comment = "gh {} comment N --repo %s --body-file F"
        no_way = 'has no logged way past: say it in other words, or ask a person to start the harness with T3_TEXT_LEAK_OFF="reason".'
        above = "put its file and line on a line of their own above the text, which stays as it was"
        table = [  # the tool, its command, words the agent needs with it
            ("pull_request_create", "pr-open --repo %s --title T --body-file F", "with --base and --draft added if the call had them"),
            ("pull_request_update", "pr-open --edit N --repo %s --title T --body-file F", "The title or body of a closed or merged pull request " + no_way),
            ("pull_request_respond", comment.format("pr"), "for a review thread, " + above),
            ("pull_request_review", comment.format("pr"), "for a line comment, " + above),
            ("create_issue", "issue-open --repo %s --title T --body-file F", "With --label and --assignee added if the call had them"),
            ("comment_on_issue", comment.format("issue"), "F is a file with the text")]
        self.assertEqual([row[0] for row in table], list(self.TOOLS))
        for tool, command, words in table:
            for repo, shown in (("acme/app", "acme/app"), (self.UNKNOWN, "OWNER/REPO")):
                for args in ({}, {"private": tool != "pull_request_create"}):  # only a new pull request can be private
                    with self.subTest(tool=tool, repo=repo, args=args):
                        said, _, last = self.leak.way_past(self.a_call(tool, args), repo).rpartition("\n")
                        self.assertEqual(last, '  PUBLIC_TEXT_SKIP="reason" ' + command.replace("%s", shown))
                        self.assertIn(words, said)
                        self.assertEqual("text for any place but GitHub " + no_way in said, repo == self.UNKNOWN)
        for repo in ("acme/app", self.UNKNOWN):
            self.assertEqual(self.leak.way_past(self.a_call("pull_request_create", {"private": True}), repo), "A false hit: a private pull request " + no_way)

    def test_run_check(self):
        broke = "t3-text-made: create_issue was not sent, because the check broke: %s. A person can switch it off: start the harness with T3_TEXT_MADE_OFF=\"reason\"."
        app = '{"repo": "acme/app"}'
        table = [  # what the check does, the switch, the refusal, the row in the log, whether the check ran
            ("return None, " + app, None, None, {"action": "allow", "repo": "acme/app"}, True),
            ("return 'Say why.', " + app, None, "t3-text-made: create_issue was not sent. Say why.", {"action": "refuse", "repo": "acme/app"}, True),
            ("raise RuntimeError('SECRET')", None, broke % "RuntimeError", {"action": "error", "reason": "RuntimeError"}, True),
            ("raise UnicodeError('SECRET')", None, broke % "UnicodeError", {"action": "error", "reason": "UnicodeError"}, True),
            ("raise CheckBroken('the table is missing')", None, broke % "the table is missing", {"action": "error", "reason": "the table is missing"}, True),
            ("return 'Say why.', {}", "a false hit", None, {"action": "override", "reason": "a false hit"}, False),
            ("return 'Say why.', {}", "  ", "t3-text-made: create_issue was not sent. Say why.", {"action": "refuse"}, True)]
        call = self.a_call("create_issue", texts=[("title", "SECRET")], cwd="/work")
        sys.path.insert(0, str(self.home))
        self.addCleanup(sys.path.remove, str(self.home))
        self.addCleanup(sys.modules.pop, "t3_text_made", None)
        for does, switch, want, row, ran in table:
            with self.subTest(does=does, switch=switch):
                self.log.unlink(missing_ok=True)
                # a check as the gate finds one: a file on its import path. It keeps the calls it gets.
                (self.home / "t3_text_made.py").write_text("from t3_text_gate import CheckBroken\ncalls = []\n\n\ndef check(call):\n    calls.append(call)\n    %s\n" % does)
                sys.modules.pop("t3_text_made", None)
                importlib.invalidate_caches()
                os.environ.pop("T3_TEXT_MADE_OFF", None)
                if switch is not None:
                    os.environ["T3_TEXT_MADE_OFF"] = switch
                self.assertEqual(self.gate.run_check("made", call), want)
                made = sys.modules.get("t3_text_made")
                self.assertEqual(made.calls if made else [], [call] if ran else [])
                self.assert_one_row({"rule": "t3-text-made", "tool": "create_issue", "harness": "claude", "cwd": "/work", **row})
        self.log.unlink()
        self.assertEqual(self.gate.run_check("nowhere", call), broke.replace("made", "nowhere").replace("MADE", "NOWHERE") % "ModuleNotFoundError")
        self.assert_one_row({"rule": "t3-text-nowhere", "tool": "create_issue", "harness": "claude", "cwd": "/work", "action": "error", "reason": "ModuleNotFoundError"})

    def assert_one_row(self, want):
        text = self.log.read_text()
        self.assertNotIn("SECRET", text)
        (row,) = [json.loads(line) for line in text.splitlines()]
        self.assertRegex(row.pop("ts"), r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertGreaterEqual(row.pop("duration_s"), 0)
        self.assertEqual(row, want)

    def checker(self, status, stderr=None):
        """Put a small program where public-text-check belongs. It writes down what it was given and ends with STATUS (below 0: by that signal). With no STDERR it names
        each line that holds HIT, in the words of public-text-check."""
        program = self.home / ".local/bin/public-text-check"
        program.parent.mkdir(parents=True, exist_ok=True)
        program.write_text("home, status, stderr = %r, %r, %r\n" % (str(self.home), status, stderr) + CHECKER)
        (self.home / "asked.json").unlink(missing_ok=True)

    def asked(self):
        return json.loads((self.home / "asked.json").read_text())

    def test_run_checker(self):
        files = [("commit", str(self.home / "one")), ("comment", str(self.home / "two"))]
        for _, path in files:
            Path(path).write_text("a\nHIT\n")
        with self.assertRaises(self.gate.CheckBroken) as raised:
            self.leak.run_checker("acme/app", files)
        self.assertEqual(str(raised.exception), "public-text-check is missing (apply the dotfiles)")
        os.environ["PUBLIC_TEXT_SKIP"] = "a false hit"
        for given in (files, files[:1]):
            for status in (0, 1, 2, 3, -9):
                with self.subTest(given=given, status=status):
                    self.checker(status, "two\nlines\n")
                    self.assertEqual(self.leak.run_checker("acme/app", given), (status, "two\nlines\n"))
                    self.assertEqual(self.asked()["args"], ["--repo", "acme/app", "--caller", "t3-tools", *(word for surface, path in given for word in ("--file", surface + "=" + path))])
                    self.assertIsNone(self.asked()["skip"])  # the skip of the other doors does not reach it

    def test_check_maps_a_hit_back_to_its_field_and_line(self):
        table = [  # the texts, with | for a line end; the hits; the files the checker gets
            ([("title", "HIT")], [("title", 1)], {"commit": "HIT"}),
            ([("title", "a|HIT")], [("title", 2)], {"commit": "a\nHIT"}),
            ([("body", "HIT|b|HIT")], [("body", 1), ("body", 3)], {"comment": "HIT\nb\nHIT"}),
            ([("body", "||HIT|")], [("body", 3)], {"comment": "\n\nHIT\n"}),
            ([("title", "a|HIT"), ("body", "b|c|HIT")], [("title", 2), ("body", 3)], {"commit": "a\nHIT", "comment": "b\nc\nHIT"}),
            ([("body", "b|"), ("comments[0].body", "HIT"), ("comments[1].body", "c|d|HIT"), ("comments[4].body", "|HIT")],
             [("comments[0].body", 1), ("comments[1].body", 3), ("comments[4].body", 2)], {"comment": "b\n\nHIT\nc\nd\nHIT\n\nHIT"})]
        for texts, hits, files in table:
            for end in ("\n", "\r\n", "\r"):
                with self.subTest(texts=texts, end=end):
                    self.checker(1)
                    call = self.a_call("pull_request_review", {"repository": "acme/app"}, [(field, text.replace("|", end)) for field, text in texts])
                    refusal, details = self.leak.check(call)
                    self.assertEqual((self.asked()["args"][:2], self.asked()["texts"]), (["--repo", "acme/app"], files))
                    self.assertEqual(re.findall(r"^  (\S+) line (\d+): made up$", refusal, re.M), [(field, str(line)) for field, line in hits])
                    self.assertEqual(details["matched"], [{"field": field, "line": line, "class": "made up"} for field, line in hits])
                    self.assertEqual(details["repo"], "acme/app")
                    self.assertNotIn("HIT", refusal + json.dumps(details))
                    self.assertTrue(refusal.endswith(self.leak.way_past(call, "acme/app")))
                    self.assertEqual([path for path in self.asked()["paths"] if Path(path).exists()], [])

    def test_check_reads_the_exit_status(self):
        call = self.a_call("comment_on_issue", {"key": "acme/app#7"}, [("body", "HIT")])
        self.checker(0)
        refusal, details = self.leak.check(call)
        self.assertEqual((refusal, details), (None, {"repo": "acme/app"}))
        self.checker(1)
        self.assertIn("  body line 1: made up\n", self.leak.check(call)[0])
        for status in (2, 3, -9):
            with self.subTest(status=status):
                self.checker(status, "SECRET")
                with self.assertRaises(self.gate.CheckBroken) as raised:
                    self.leak.check(call)
                self.assertEqual(str(raised.exception), "public-text-check could not check the text (exit %d; its log says why)" % status)
                self.assertEqual([path for path in self.asked()["paths"] if Path(path).exists()], [])


class Installers(unittest.TestCase):
    def test_every_harness_watches_exactly_the_tools_of_the_gate(self):
        for harness, name in (("claude", "mcp__t3-code__%s"), ("claude", "mcp__t3_code__%s"), ("codex", "mcp__t3_code__%s"), ("codex", "mcp__t3-code__%s"), ("cursor", "MCP:%s"), ("antigravity", "mcp_t3-code_%s")):
            ((matcher, _, timeout),) = installed(harness)
            self.assertEqual(timeout, 60)
            self.assertEqual([t for t in TOOL_FIELDS if not re.search(matcher, name % t)], [], harness)
            self.assertEqual([t for t in ("pull_request_merge", "pull_request_read", "t3_create_issue", "create_issues") if re.search(matcher, name % t)], [], harness)
            self.assertEqual(sorted(re.search(r"\(((?:[a-z0-9_]+\|)+[a-z0-9_]+)\)", matcher).group(1).split("|")), sorted([*TOOL_FIELDS, "t3_thread_launch", "create_threads", "delegate_task", "t3_thread_send", *(["tool_call"] if harness == "antigravity" else [])]), harness)
        # Cursor names a deferred call by this one tool, for every server
        self.assertEqual([n for n in ("CallDynamicTool", "CallDynamicTools", "MyCallDynamicTool", "Shell") if re.search(installed("cursor")[0][0], n)], ["CallDynamicTool"])
        # Antigravity names T3's wrapper tool, and one tool for every server from its settings file
        self.assertEqual([n for n in ("mcp_t3-code_tool_call", "mcp_t3-code_tool_search", "call_mcp_tool", "run_command") if re.search(installed("antigravity")[0][0], n)],
                         ["mcp_t3-code_tool_call", "call_mcp_tool"])
        pi = (ROOT / "dot_pi/private_agent/extensions/t3-text-gate/index.ts").read_text()
        self.assertEqual(sorted(re.search(r"__\(([a-z0-9_|]+)\)\$/", pi).group(1).split("|")), sorted([*TOOL_FIELDS,"t3_thread_launch","create_threads","delegate_task", "t3_thread_send"]))
        gate = (HOOKS / "t3_text_gate.py").read_text()
        self.assertEqual(sorted(re.findall(r'^    "([a-z_]+)": \(', gate, re.M)), sorted(TOOL_FIELDS))

    def test_a_changed_codex_entry_is_replaced_in_place_and_a_second_run_changes_nothing(self):
        source = "dot_codex/modify_hooks.json.tmpl"
        doc = json.loads(install(source, "{}"))
        groups = doc["hooks"]["PreToolUse"]
        (at,) = [i for i, g in enumerate(groups) if "t3_text_gate.py" in g["hooks"][0]["command"]]
        want = groups[at]
        other = {"matcher": "^Bash$", "hooks": [{"type": "command", "command": "echo mine"}]}
        for old in ({**want, "matcher": "^old$"}, {**want, "hooks": [{**want["hooks"][0], "command": 'python3 "$HOME/hooks/t3_text_gate.py"'}]}):
            doc["hooks"]["PreToolUse"] = groups[:at] + [old, other] + groups[at + 1:]
            once = install(source, json.dumps(doc))
            self.assertEqual(json.loads(once)["hooks"]["PreToolUse"], groups[:at] + [want, other] + groups[at + 1:])
            self.assertEqual(install(source, once), once)

    def test_a_second_claude_cursor_or_antigravity_install_changes_nothing(self):
        for source in ("dot_claude/modify_settings.json.tmpl", "dot_cursor/modify_hooks.json.tmpl", "dot_gemini/config/modify_hooks.json.tmpl"):
            once = install(source, "{}")
            self.assertEqual(install(source, once), once)

    def test_codex_is_told_to_trust_the_command_it_is_given(self):
        text = (ROOT / "run_after_90_codex_hook_trust.sh.tmpl").read_text()
        done = subprocess.run(["chezmoi", "--source", str(source_slice.source_for(text)), "execute-template", "--override-data", '{"profile": "personal"}'],
                              input=text, capture_output=True, text=True, timeout=60)
        self.assertIn("T3_TEXT_CMD='%s'" % installed("codex")[0][1].replace("'", "'\\''"), done.stdout)

    def test_a_row_that_covers_a_title_covers_a_commit_message_too(self):
        # the leak check reads a title as a commit message, so a row for titles alone would be missed
        for row in json.loads(public_text_table.render())["classes"]:
            surfaces = row.get("surfaces", ["title", "commit"])
            self.assertFalse("title" in surfaces and "commit" not in surfaces, row["name"])


COMMANDS = {harness: installed(harness)[0][1] for harness in ("claude", "codex", "cursor", "antigravity")}

if __name__ == "__main__":
    unittest.main()
