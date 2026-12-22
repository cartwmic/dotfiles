"""A raw merge of dotfiles is stopped in every agent harness, judged as each harness judges it (tests/promises.toml holds every pull request to this).

All five ask one script, and each needs something else before it stops a command: Claude Code an exit 2, Codex an exit 2 with a reason, Pi an exit 2 with a phrase its
extension looks for, Cursor and Antigravity the answer of their adapter. So this installs the personal profile's hooks in a scratch home, gives each harness's own hook
a merge as text, and reads the answer as the harness does. The words of the refusal are free as long as all five still stop it. No merge is run: `gh` is a stand-in.
"""
import json
import os
import re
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


def said(done, key):
    """The answer an adapter prints, or None when it prints none."""
    return json.loads(done.stdout).get(key) if done.returncode == 0 and done.stdout.strip() else None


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

    def hooks(self, template, tool):
        """The commands the installed settings run before `tool`."""
        text = (ROOT / template).read_text()
        config = self.home / "chezmoi.json"
        config.write_text('{"data": {"profile": "personal", "hub": {"enabled": false}}}')
        rendered = self.run_in_home("chezmoi", "--source", str(source_slice.source_for(text)), "--config", str(config), "execute-template", stdin=text)
        self.assertEqual(rendered.returncode, 0, rendered.stderr)
        script = self.home / "install"
        script.write_text(rendered.stdout)
        settings = json.loads(self.run_in_home("sh", str(script), stdin="{}").stdout)
        named = [value for value in settings.values() if isinstance(value, dict)]  # `hooks`, or in Antigravity's file one entry per hook name
        groups = [group for events in named for key in ("PreToolUse", "preToolUse") for group in events.get(key, [])]
        return [hook["command"] for group in groups if re.fullmatch(group.get("matcher", ".*"), tool) for hook in group.get("hooks", [group])]

    def assert_stops(self, template, tool, payload, stops):
        commands = self.hooks(template, tool)
        for command, stopped in ((MERGE, True), (READ, False)):
            answers = [self.run_in_home("sh", "-c", hook, stdin=json.dumps(payload(command))) for hook in commands]
            self.assertEqual(any(stops(done) for done in answers), stopped, (command, answers))

    def claude_payload(self, command):
        return {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(self.home)}

    def test_pi(self):
        for command, stopped in ((MERGE, True), (READ, False)):
            done = self.run_in_home("node", "--input-type=module", "-e", PI, str(ROOT / "dot_pi/private_agent/extensions/refuse-pattern-kill/index.ts"), command)
            self.assertEqual(done.stdout.strip(), json.dumps(stopped), done.stderr)

    def test_claude_code(self):
        self.assert_stops("dot_claude/modify_settings.json.tmpl", "Bash", self.claude_payload, lambda done: done.returncode == 2)

    def test_codex(self):
        # Exit 2 with nothing on stderr is a failed hook to Codex, and the command runs.
        self.assert_stops("dot_codex/modify_hooks.json.tmpl", "Bash", self.claude_payload, lambda done: done.returncode == 2 and done.stderr.strip() != "")

    def test_cursor(self):
        self.assert_stops("dot_cursor/modify_hooks.json.tmpl", "Shell", lambda command: {"hook_event_name": "preToolUse", "tool_name": "Shell", "tool_input": {
            "command": command, "cwd": str(self.home)}}, lambda done: said(done, "permission") == "deny")

    def test_antigravity(self):
        self.assert_stops("dot_gemini/config/modify_hooks.json.tmpl", "run_command", lambda command: {"hookEventName": "PreToolUse", "cwd": str(self.home), "toolCall": {
            "name": "run_command", "args": {"CommandLine": command}}}, lambda done: said(done, "decision") == "deny")


if __name__ == "__main__":
    unittest.main()
