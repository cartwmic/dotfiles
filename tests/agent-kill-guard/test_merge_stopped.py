"""A raw merge of dotfiles is stopped in every agent harness, judged as each harness judges it (tests/promises.toml holds every pull request to this).

All five ask one script, and each needs something else before it stops a command: Claude Code an exit 2, Codex an exit 2 with a reason, Pi an exit 2 with a phrase its
extension looks for, Cursor and Antigravity the answer of their adapter. So this installs the personal profile's hooks in a scratch home, gives the hooks of each harness
a merge as text, and wants one that stops it and lets a read through. The words of the refusal are free. No merge is run: `gh` is a stand-in.

It runs the installed hook. Whether a harness's settings still call it is not checked here.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/support"))
import hooks_render  # noqa: E402
import source_slice  # noqa: E402

# Both checks are in front, so only the rule that asks for `land` refuses it.
MERGE = "ci-main-status --merge-gate made-up && pr-body-check made-up 7 && gh pr merge 7 -R o/made-up --match-head-commit " + "a" * 40
READ = "gh pr view 7 -R o/made-up"
GH = """#!/bin/sh
case "$2" in repos/*/protection/*) echo '{"contexts":["land/reviewed"]}' ;; *) exit 1 ;; esac
"""
PI = """
const { default: extension } = await import(process.argv[1]);
let handler;
extension({ on: (name, does) => { if (name === "tool_call") handler = does; } });
const answer = await handler({ toolName: "bash", input: { command: process.argv[2] } }, {});
console.log(JSON.stringify(answer?.block === true));
"""


def under(value, key):
    """Every value under a key of this name, at any depth."""
    for name, inner in value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, list) else ():
        if name == key:
            yield inner
        yield from under(inner, key)


def said(done, key):
    """The answer an adapter prints, or None when it prints none."""
    try:
        return json.loads(done.stdout).get(key) if done.returncode == 0 else None
    except (ValueError, AttributeError):  # another hook, which prints something else
        return None


class MergeStopped(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        for source, target in ((hooks_render.hooks_dir("personal"), ".local/share/agent-harness/hooks"), (ROOT / "dot_cursor/hooks", ".cursor/hooks")):
            shutil.copytree(source, self.home / target)
            for path in (self.home / target).glob("executable_*"):
                path.rename(path.with_name(path.name.removeprefix("executable_")))
        (self.home / "bin").mkdir()
        (self.home / "bin/gh").write_text(GH)
        (self.home / "bin/gh").chmod(0o755)
        self.env = dict(HOME=str(self.home), PATH="%s:%s" % (self.home / "bin", os.environ["PATH"]), AGENT_HARNESS_PROFILE="personal", AGENT_HARNESS_GUARD_LOG=os.devnull)

    def run_in_home(self, *args, stdin=""):
        return subprocess.run(args, input=stdin, capture_output=True, text=True, env=self.env, cwd=self.home, timeout=60)

    def installed(self, template):
        """The file the template writes on a new machine, as text."""
        text = (ROOT / template).read_text()
        config = self.home / "chezmoi.json"
        config.write_text('{"data": {"profile": "personal", "hub": {"enabled": false}}}')
        rendered = self.run_in_home("chezmoi", "--source", str(source_slice.source_for(text)), "--config", str(config), "execute-template", stdin=text)
        self.assertEqual(rendered.returncode, 0, rendered.stderr)
        script = self.home / "install"
        script.write_text(rendered.stdout)
        done = self.run_in_home("sh", str(script))
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def assert_stops(self, template, event, payload, stops):
        def refuses(hook, command):
            return stops(self.run_in_home("sh", "-c", hook, stdin=json.dumps(payload(command))))
        hooks = [hook for entries in under(json.loads(self.installed(template)), event) for hook in under(entries, "command")]
        self.assertTrue(any(refuses(hook, MERGE) and not refuses(hook, READ) for hook in hooks), "no %s hook stops a merge and lets a read through: %s" % (event, hooks))

    def claude_payload(self, command):
        return {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(self.home)}

    def test_pi(self):
        for command, stopped in ((MERGE, True), (READ, False)):
            done = self.run_in_home("node", "--input-type=module", "-e", PI, str(ROOT / "dot_pi/private_agent/extensions/refuse-pattern-kill/index.ts"), command)
            self.assertEqual(done.stdout.strip(), json.dumps(stopped), done.stderr)

    def test_claude_code(self):
        self.assert_stops("dot_claude/modify_settings.json.tmpl", "PreToolUse", self.claude_payload, lambda done: done.returncode == 2)

    def test_codex(self):
        # Exit 2 with nothing on stderr is a failed hook to Codex, and the command runs.
        self.assert_stops("dot_codex/modify_hooks.json.tmpl", "PreToolUse", self.claude_payload, lambda done: done.returncode == 2 and done.stderr.strip() != "")

    def test_cursor(self):
        self.assert_stops("dot_cursor/modify_hooks.json.tmpl", "preToolUse", lambda command: {"hook_event_name": "preToolUse", "tool_name": "Shell", "tool_input": {
            "command": command, "cwd": str(self.home)}}, lambda done: said(done, "permission") == "deny")

    def test_antigravity(self):
        self.assert_stops("dot_gemini/config/modify_hooks.json.tmpl", "PreToolUse", lambda command: {"hookEventName": "PreToolUse", "cwd": str(self.home), "toolCall": {
            "name": "run_command", "args": {"CommandLine": command}}}, lambda done: said(done, "decision") == "deny")


if __name__ == "__main__":
    unittest.main()
