"""A scratch HOME with the three checks deployed as chezmoi deploys them, and `attempt`: one agent call made the way each of the five apps makes it.

The hook entries are the ones the real templates render for the personal profile. `attempt` honours each entry's matcher, limit and refuse setting as the app was seen to
(Claude Code 2.1.355, Codex 0.179, Antigravity 1.6.1; Cursor by its documents), and carries the call out only when no entry refuses it. The proof that a call ran is the file it makes.
Pi has no entries: the three extensions run in node, registered as Pi registers them.
"""
import functools
import hashlib
import json
import os
import re
import select
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/shx"))
sys.path.insert(0, str(ROOT / "tests/support"))
import hooks_render  # noqa: E402
import test_agent_access as access  # noqa: E402  (the chezmoi helper)

APPS = ("claude", "codex", "cursor", "antigravity", "pi")
TEMPLATES = {"claude": "dot_claude/modify_settings.json.tmpl", "codex": "dot_codex/modify_hooks.json.tmpl",
             "cursor": "dot_cursor/modify_hooks.json.tmpl", "antigravity": "dot_gemini/config/modify_hooks.json.tmpl"}
EXTENSIONS = ("refuse-pattern-kill", "shartifact-vouch")
HOOKS = ".local/share/agent-harness/hooks"
# real-clock: exercise the app’s own deadline against a check that returns late
SLOW = "import time\ntime.sleep(%g)\n"
FOREVER = 60  # far past every limit a test here waits for; it ends by itself, so a program whose check was stopped does not stay behind
# real-clock: outlast the real hook timeout but self-terminate if the app leaves an orphan
HANGS = "exec sleep %d" % FOREVER  # a looked-up program that never answers in time
WORDS = "Words to publish.\n"
PAGE = {"title": "A page", "kind": "markdown", "content": "<!-- vouched-file: /vouched/page.md -->\n" + WORDS}
VOUCHED = json.dumps({"file": "/vouched/page.md", "sha256": hashlib.sha256(WORDS.encode()).hexdigest(), "sign_off": True})
PI_RUN = """
import { pathToFileURL } from "node:url";
const [home, tool, input] = process.argv.slice(1);
const handlers = [];
const pi = new Proxy({}, { get: (_, name) => (event, handler) => { if (name === "on" && event === "tool_call") handlers.push(handler); } });
for (const name of %s) (await import(pathToFileURL(`${home}/.pi/agent/extensions/${name}/index.ts`).href)).default(pi);
const ctx = { cwd: home, hasUI: false, ui: { notify() {} }, sessionManager: { getSessionId: () => "s", getSessionFile: () => undefined } };
for (const handler of handlers) {
  const answer = await handler({ toolName: tool, input: JSON.parse(input) }, ctx);
  if (answer?.block) { process.stdout.write(answer.reason); process.exit(0); }
}
""" % json.dumps(EXTENSIONS)


@functools.cache
def rendered(app, profile="personal"):
    """The app's hook file as a first apply writes it."""
    script = access.chezmoi(profile, "execute-template", stdin=(ROOT / TEMPLATES[app]).read_text())
    with tempfile.NamedTemporaryFile("w", suffix=".sh") as handle:  # a file: the Codex script runs itself again by its own path
        handle.write(script)
        handle.flush()
        done = subprocess.run(["sh", handle.name], input="", capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def entries(app, profile="personal"):
    """[(matcher, handler)] of our hooks that run before a tool call."""
    doc = rendered(app, profile)
    if app == "cursor":
        found = [(h.get("matcher"), h) for h in doc["hooks"]["preToolUse"]]
    elif app == "antigravity":
        found = [(g["matcher"], h) for hook in doc.values() for g in hook.get("PreToolUse", []) for h in g["hooks"]]
    else:
        found = [(g["matcher"], h) for g in doc["hooks"]["PreToolUse"] for h in g["hooks"]]
    return [(matcher, h) for matcher, h in found if re.search(r"agent-harness/hooks|\.cursor/hooks", h["command"])]


def matches(app, matcher, tool):
    if matcher in (None, "", "*"):
        return True
    return re.search(matcher, tool) is not None if app == "codex" else re.fullmatch(matcher, tool) is not None


class LogPipe:
    """The guard log as a named pipe. Another process writes the note about a slow check, so the line can come just after the answer: reading a pipe waits for it."""

    def __init__(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        os.mkfifo(path)
        self.path = path
        self.end = None

    def open(self):
        self.end = os.open(self.path, os.O_RDWR)  # for writing too, so that it opens at once and a writer never waits
        return self

    def close(self):
        os.close(self.end)

    def notes(self, checks):
        """The notes about slow checks, read until `checks` different checks have one. A pipe that stays quiet gives what came."""
        text = b""
        while True:
            lines = [json.loads(line) for line in text.splitlines()] if text.endswith(b"\n") else []
            found = [line for line in lines if line["action"] == "slow"]
            if len({line["check"] for line in found}) >= checks or not select.select([self.end], [], [], 30)[0]:
                return found
            text += os.read(self.end, 65536)


class Machine:
    """A scratch computer. `slow` puts a check that really sleeps on it; `limit` shortens one limit in the deployed copy."""

    def __init__(self, test):
        self.home = Path(tempfile.mkdtemp(prefix="guard-deadline-")).resolve()
        test.addCleanup(shutil.rmtree, self.home, True)
        self.hooks = self.home / HOOKS
        self.bin = self.home / "bin"
        self.bin.mkdir()
        self.deploy(hooks_render.hooks_dir("personal"), self.hooks)
        self.deploy(ROOT / "dot_cursor/hooks", self.home / ".cursor/hooks")
        for name in EXTENSIONS:
            self.deploy(ROOT / "dot_pi/private_agent/extensions" / name, self.home / ".pi/agent/extensions" / name)
        (self.hooks / "profile").write_text("personal\n")
        self.log = self.home / ".local/state/agent-harness/guard.jsonl"
        self.env = {"HOME": str(self.home), "PATH": "%s:%s" % (self.bin, os.environ["PATH"]), "LANG": "C.UTF-8", "SHARTIFACT_VOUCH_BIN": str(self.bin / "vouch")}
        self.program("vouch", "echo '%s'" % VOUCHED)
        self.program("gh", "echo '{}'")

    @staticmethod
    def deploy(source, target):
        target.mkdir(parents=True)
        for path in source.iterdir():
            if path.is_file() and ".test." not in path.name:
                shutil.copy(path, target / path.name.removeprefix("executable_"))

    def program(self, name, body):
        (self.bin / name).write_text("#!/bin/sh\n%s\n" % body)
        (self.bin / name).chmod(0o755)

    def limit(self, name, constant, seconds):
        path = self.hooks / name
        text, count = re.subn(r"(?m)^%s = [\d.]+" % constant, "%s = %g" % (constant, seconds), path.read_text())
        assert count == 1, (name, constant, count)
        path.write_text(text)

    def slow(self, name, seconds):
        """`name` in the hooks folder sleeps before it does its work."""
        path = self.hooks / name
        path.write_text(SLOW % seconds + path.read_text())

    def refusals(self):
        """The guard log's lines for checks that ran out of time."""
        lines = [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []
        return [line for line in lines if "timed_out_s" in line]

    def attempt(self, app, tool, value):
        """An agent's call: `shell` with a command, or `publish` with a page. Returns (whether it ran, what the agent reads)."""
        text = self.refused(app, tool, value)
        if text is None and tool == "shell":
            subprocess.run(["sh", "-c", value], cwd=self.home, env=self.env, timeout=30)
        elif text is None:
            (self.home / ("published-" + app)).write_text(value["content"])
        return text is None, text or ""

    def refused(self, app, tool, value):
        """What the agent reads when its call is refused, else None. Beside the tools of `attempt` there is `write`, which writes the file `value`, for every app but Codex."""
        if app == "pi":
            name, args = {"shell": ("bash", {"command": value}), "write": ("write", {"path": value, "content": "x"})}.get(tool) or ("mcp__shartifacts__create_artifact", value)
            done = subprocess.run(["node", "--input-type=module", "-e", PI_RUN, str(self.home), name, json.dumps(args)], cwd=self.home, env=self.env, capture_output=True, text=True, timeout=120)
            assert done.returncode == 0, done.stderr
            return done.stdout or None
        name, payload = self.payload(app, tool, value)
        for matcher, handler in entries(app):
            if not matches(app, matcher, name):
                continue
            command = handler["command"]
            if app == "cursor" and command.startswith("./"):
                command = str(self.home / ".cursor" / command[2:])
            try:
                done = subprocess.run(["sh", "-c", command], input=json.dumps(payload), cwd=self.home, env=self.env, capture_output=True, text=True, timeout=handler.get("timeout", 600))
            except subprocess.TimeoutExpired:
                if handler.get("onFailure") == "block":
                    return "the app's own limit ran out"
                continue
            if app in ("claude", "codex"):
                if done.returncode == 2:
                    return done.stderr.strip()
                continue
            answer = json.loads(done.stdout) if done.stdout.strip() else {}
            if "deny" in (answer.get("permission"), answer.get("decision")):
                return answer.get("agent_message") or answer.get("reason")
        return None

    def payload(self, app, tool, value):
        """(the name the app matches on, the hook payload)."""
        cwd = str(self.home)
        if tool == "write":
            if app == "antigravity":
                return "write_file", {"toolCall": {"name": "write_file", "args": {"Path": value, "Content": "x", "Overwrite": True}}, "conversationId": "c"}
            return "Write", {"tool_name": "Write", "tool_input": {"file_path": value, "content": "x"}, "cwd": cwd, "session_id": "s"}
        if app == "antigravity":
            args = {"CommandLine": value, "Cwd": cwd} if tool == "shell" else {"ServerName": "shartifacts", "ToolName": "create_artifact", "Arguments": value}
            name = "run_command" if tool == "shell" else "call_mcp_tool"
            return name, {"toolCall": {"name": name, "args": args}, "conversationId": "c"}
        if app == "cursor":
            name = "Shell" if tool == "shell" else "MCP:create_artifact"
            return name, {"tool_name": name, "tool_input": {"command": value, "cwd": cwd} if tool == "shell" else value}
        name = "Bash" if tool == "shell" else "mcp__shartifacts__create_artifact"
        return name, {"tool_name": name, "tool_input": {"command": value} if tool == "shell" else value, "cwd": cwd, "session_id": "s"}
