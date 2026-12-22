"""A raw merge of dotfiles is stopped in every agent harness, judged as each harness judges it (tests/promises.toml holds every pull request to this).

All five ask one script, and each needs something else before it stops a command: Claude Code an exit 2, Codex an exit 2 with a reason, Pi an exit 2 with a phrase its
extension looks for, Cursor and Antigravity the answer of their adapter. So this installs the personal profile's hooks in a scratch home, gives each harness's own hook
a merge as text, and reads the answer as the harness does. The words of the refusal are free as long as all five still stop it. No merge is run: `gh` is a stand-in.
"""
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from typing import Callable, NamedTuple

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


PI_EXTENSION = "extensions/refuse-pattern-kill"


class Harness(NamedTuple):
    """The form in which this repo writes its shell guard for one harness, and what turns off the whole file."""
    template: str
    tool: str                     # its name for a shell
    event: str                    # exactly as it writes it: another case is another event, or none
    matcher: str                  # what the repo writes; the tool's plain name, alone or in a `|` list, is known too
    needs: frozenset              # the keys of the guard's entry, its group's and its hook's together; `type` and `timeout` may be there too
    off: Callable                 # settings -> true when the harness runs no hook of this file, or not ours
    places: Callable = lambda settings: [({}, settings.get("hooks", {}))]   # settings -> [(the switches of a place, its events)]
    config: str = ""              # a second file with a switch; it is `settings["config"]` to `off`


def codex_off(settings):
    """Codex drops the whole hooks.json for a key it does not know; config.toml has a switch for all hooks and one for each."""
    config = settings.get("config", {})
    features, states = config.get("features", {}), config.get("hooks", {}).get("state", {})
    return (bool(set(settings) - {"description", "hooks", "config"}) or False in (features.get("hooks"), features.get("codex_hooks"))
            or any(":pre_tool_use:" in key and state.get("enabled") is False for key, state in states.items()))


# Cursor refuses the whole file for an event it does not know. From the validator of its CLI 2026.12.15.
CURSOR_EVENTS = set("""beforeShellExecution beforeMCPExecution afterShellExecution afterMCPExecution beforeReadFile afterFileEdit beforeTabFileRead afterTabFileEdit stop
    beforeSubmitPrompt afterAgentResponse afterAgentThought sessionStart sessionEnd preCompact subagentStart subagentStop preToolUse postToolUse postToolUseFailure workspaceOpen""".split())
GROUPED = frozenset({"matcher", "hooks", "type", "command"})
CLAUDE = Harness("dot_claude/modify_settings.json.tmpl", "Bash", "PreToolUse", "Bash|Monitor|Glob|Grep", GROUPED, lambda settings: settings.get("disableAllHooks", False) is not False)
CODEX = Harness("dot_codex/modify_hooks.json.tmpl", "Bash", "PreToolUse", "^Bash$", GROUPED, codex_off, config="dot_codex/modify_private_config.toml.tmpl")
CURSOR = Harness("dot_cursor/modify_hooks.json.tmpl", "Shell", "preToolUse", "Shell", frozenset({"matcher", "command"}),
                 lambda settings: type(settings.get("version")) is not int or settings["version"] < 1 or not set(settings.get("hooks", {})) <= CURSOR_EVENTS)
ANTIGRAVITY = Harness("dot_gemini/config/modify_hooks.json.tmpl", "run_command", "PreToolUse", "run_command", GROUPED | {"enabled"}, lambda _: False,
                      lambda settings: [({key: entry[key] for key in entry if key != "PreToolUse"}, entry) for entry in settings.values() if isinstance(entry, dict)])
OFF, NO_GUARD = "the harness does not load these hooks", "no hook of the event stops this command"
UNKNOWN = ("this test does not know this form of the guard's entry: check it in the harness's documentation, then add it here "
           "(an `if`, for one, keeps the guard from seeing every command)")


def known(harness, entry):
    plain = re.fullmatch(r"\w+(\|\w+)*", str(entry.get("matcher"))) and harness.tool in entry["matcher"].split("|")
    timeout = entry.get("timeout", 60)
    return (harness.needs <= set(entry) <= harness.needs | {"type", "timeout"} and (plain or entry["matcher"] == harness.matcher)
            and entry.get("type", "command") == "command" and entry.get("enabled", True) is True and type(timeout) is int and timeout >= 10)


def problem(harness, settings, stops):
    """Why a command may run with these settings, or "" when the harness waits for our guard. `stops` tells whether a hook's command refuses it."""
    if harness.off(settings):
        return OFF
    ours = [{**switches, **group, **hook} for switches, events in harness.places(settings) for group in events.get(harness.event, [])
            for hook in group.get("hooks", [group]) if stops(hook.get("command"))]
    return "" if any(known(harness, entry) for entry in ours) else UNKNOWN if ours else NO_GUARD


def pi_leaves_out(settings):
    """Pi loads the extensions in its folder by itself. `!` takes out what its pattern matches, unless `+` names the exact file; `-` takes it out in any case."""
    entries, names = settings.get("extensions", []), [PI_EXTENSION, PI_EXTENSION + "/index.ts"]
    signs = "-" if "+" + names[1] in entries else "-!"
    return any(entry[:1] in signs and fnmatch.filter(names, "*" + entry[1:].removeprefix("./").rstrip("/")) for entry in entries if entry)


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
        self.assertEqual(done.returncode, 0, done.stderr)  # an installer that dies prints nothing, and nothing looks like no switch
        return done.stdout

    def assert_stops(self, harness, payload, stops):
        settings = json.loads(self.installed(harness.template))
        if harness.config:
            settings["config"] = tomllib.loads(self.installed(harness.config))
        for command, expected in ((MERGE, ""), (READ, NO_GUARD)):
            self.assertEqual(problem(harness, settings, lambda hook: bool(hook) and stops(self.run_in_home("sh", "-c", hook, stdin=json.dumps(payload(command))))), expected, command)

    def claude_payload(self, command):
        return {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(self.home)}

    def test_pi(self):
        self.assertFalse(pi_leaves_out(json.loads(self.installed("dot_pi/private_agent/modify_private_settings.json.tmpl"))))
        for command, stopped in ((MERGE, True), (READ, False)):
            done = self.run_in_home("node", "--input-type=module", "-e", PI, str(ROOT / "dot_pi/private_agent" / PI_EXTENSION / "index.ts"), command)
            self.assertEqual(done.stdout.strip(), json.dumps(stopped), done.stderr)

    def test_claude_code(self):
        self.assert_stops(CLAUDE, self.claude_payload, lambda done: done.returncode == 2)

    def test_codex(self):
        # Exit 2 with nothing on stderr is a failed hook to Codex, and the command runs.
        self.assert_stops(CODEX, self.claude_payload, lambda done: done.returncode == 2 and done.stderr.strip() != "")

    def test_cursor(self):
        self.assert_stops(CURSOR, lambda command: {"hook_event_name": "preToolUse", "tool_name": "Shell", "tool_input": {
            "command": command, "cwd": str(self.home)}}, lambda done: said(done, "permission") == "deny")

    def test_antigravity(self):
        self.assert_stops(ANTIGRAVITY, lambda command: {"hookEventName": "PreToolUse", "cwd": str(self.home), "toolCall": {
            "name": "run_command", "args": {"CommandLine": command}}}, lambda done: said(done, "decision") == "deny")


class SettingsReader(unittest.TestCase):
    """`problem` and `pi_leaves_out` on settings given as data."""

    def test_only_the_form_this_repo_writes_passes(self):
        def claude(group={}, event="PreToolUse", top={}, **hook):
            return {"hooks": {event: [{"matcher": "Bash", "hooks": [{"type": "command", "command": "guard", **hook}], **group}]}, **top}

        def codex(state="pre_tool_use", config=None, **top):
            return claude({"matcher": "^Bash$"}, top={"config": config or {"hooks": {"state": {"/x/hooks.json:%s:0:0" % state: {"enabled": False}}}}, **top})

        def cursor(version=1, events={}, **entry):
            return {"version": version, "hooks": {"preToolUse": [{"command": "guard", "matcher": "Shell", **entry}], **events}}

        def antigravity(**entry):
            return {"note": "x", "ours": {"enabled": True, **claude({"matcher": "run_command"})["hooks"], **entry}}
        table = (
            (CLAUDE, "", claude({"matcher": "Bash|Monitor|Glob|Grep"}), claude({"matcher": "Edit|Bash"}, timeout=30), claude(top={"disableAllHooks": False})),
            (CLAUDE, NO_GUARD, {}, claude(event="preToolUse"), claude(command="another")),
            (CLAUDE, OFF, claude(top={"disableAllHooks": True})),
            (CLAUDE, UNKNOWN, claude({"matcher": "Edit"}), claude({"matcher": "Ba.*"}), claude({"unheard": 1}), claude(**{"if": "Bash(git *)"}), claude(**{"async": True}), claude(type="prompt"), claude(timeout=1),
             {"hooks": {"PreToolUse": [{"matcher": "Bash", "type": "command", "command": "guard"}]}}),
            (CODEX, "", codex("stop")),
            (CODEX, OFF, codex(), codex("stop", disableAllHooks=False), codex(config={"features": {"hooks": False}}), codex(config={"features": {"codex_hooks": False}})),
            (CURSOR, "", cursor(), cursor(events={"stop": []})),
            (CURSOR, OFF, cursor(version=0), cursor(version=None), cursor(events={"PreToolUse": []}), cursor(events={"beforeLunch": []})),
            (CURSOR, UNKNOWN, cursor(matcher="Shell,Read")),
            (ANTIGRAVITY, "", antigravity()),
            (ANTIGRAVITY, UNKNOWN, antigravity(enabled=False), antigravity(unheard=1)),
        )
        for harness, expected, *cases in table:
            for settings in cases:
                with self.subTest(harness.template, settings=settings):
                    self.assertEqual(problem(harness, settings, "guard".__eq__), expected)

    def test_what_takes_the_extension_out_of_pi(self):
        name = "extensions/refuse-pattern-kill"
        for entries, expected in (([], False), (["-extensions/goal"], False), (["-" + name], True), (["!**/refuse-*"], True), (["!extensions/**", "+%s/index.ts" % name], False),
                                  (["-./%s/index.ts" % name, "+%s/index.ts" % name], True)):
            with self.subTest(entries):
                self.assertEqual(pi_leaves_out({"extensions": entries}), expected)


if __name__ == "__main__":
    unittest.main()
