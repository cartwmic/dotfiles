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
    """How a harness reads the settings this repo writes for it."""
    template: str
    tool: str                     # its name for a shell
    event: str                    # exactly as it writes it: another case is another event, or none
    places: Callable              # settings -> the objects that hold events
    off: Callable                 # (settings, place) -> true when the hooks of that place do not run
    cannot_stop: tuple = ()       # a hook with one of these set runs beside the command, or not on every command
    grouped: bool = True          # an event holds groups of hooks, not the hooks themselves
    config: str = ""              # a second file with a switch; it is `settings["config"]` to `off`


def codex_off(settings, _):
    """hooks.json has no switch, but Codex drops the whole file for a key it does not know; config.toml has one for all hooks and one for each."""
    config = settings.get("config", {})
    features, states = config.get("features", {}), config.get("hooks", {}).get("state", {})
    return (bool(set(settings) - {"description", "hooks", "config"}) or features.get("hooks", features.get("codex_hooks")) is False
            or any(state.get("enabled") is False for state in states.values()))


def cursor_off(settings, events):
    """Cursor has no switch, but it refuses the whole file without a version of 1 or more, or with an event it does not know (all of its own start small)."""
    version = settings.get("version")
    return type(version) is not int or version < 1 or any(not event[:1].islower() for event in events)


# Read in each harness's documentation and code on 22 December 2026: Claude Code's hooks reference, Codex 0.179.0, Cursor's CLI 2026.12.15, Antigravity's hooks page.
CLAUDE = Harness("dot_claude/modify_settings.json.tmpl", "Bash", "PreToolUse", lambda settings: [settings.get("hooks", {})],
                 lambda settings, _: bool(settings.get("disableAllHooks")), cannot_stop=("async", "asyncRewake", "if"))
CODEX = Harness("dot_codex/modify_hooks.json.tmpl", "Bash", "PreToolUse", lambda settings: [settings.get("hooks", {})], codex_off, cannot_stop=("async",),
                config="dot_codex/modify_private_config.toml.tmpl")
CURSOR = Harness("dot_cursor/modify_hooks.json.tmpl", "Shell", "preToolUse", lambda settings: [settings.get("hooks", {})], cursor_off, grouped=False)
ANTIGRAVITY = Harness("dot_gemini/config/modify_hooks.json.tmpl", "run_command", "PreToolUse", lambda settings: list(settings.values()),
                      lambda _, entry: entry.get("enabled") is False)


def matches(matcher, tool):
    """Nothing, an empty text and `*` mean every tool; plain names mean those tools; anything else is a pattern found anywhere in the name."""
    if matcher in (None, "", "*"):
        return True
    if re.fullmatch(r"[\w ,|-]+", matcher, re.A):
        return tool in re.split(r"\s*[|,]\s*", matcher.strip())
    return re.search(matcher, tool) is not None


def commands(harness, settings):
    """The commands `harness` runs before its shell tool, and waits for, with these settings."""
    groups = [group for place in harness.places(settings) if not harness.off(settings, place) for group in place.get(harness.event, []) if matches(group.get("matcher"), harness.tool)]
    hooks = [hook for group in groups for hook in (group.get("hooks", []) if harness.grouped else [group])]
    return [hook["command"] for hook in hooks if hook.get("type", "command") == "command" and not any(hook.get(key) for key in harness.cannot_stop)]


def pi_leaves_out(settings):
    """Pi loads the extensions in its folder by itself; an entry that starts with ! or - takes one out."""
    names = [PI_EXTENSION, PI_EXTENSION + "/index.ts"]
    return any(entry[:1] in ("!", "-") and fnmatch.filter(names, "*" + entry[1:].removeprefix("./").rstrip("/")) for entry in settings.get("extensions", []))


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
        return self.run_in_home("sh", str(script)).stdout

    def assert_stops(self, harness, payload, stops):
        settings = json.loads(self.installed(harness.template))
        if harness.config:
            settings["config"] = tomllib.loads(self.installed(harness.config))
        hooks = commands(harness, settings)
        for command, stopped in ((MERGE, True), (READ, False)):
            answers = [self.run_in_home("sh", "-c", hook, stdin=json.dumps(payload(command))) for hook in hooks]
            self.assertEqual(any(stops(done) for done in answers), stopped, (command, answers))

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
    """`commands` and `pi_leaves_out` on settings given as data."""

    def test_which_hooks_a_harness_runs_and_waits_for(self):
        hook = {"type": "command", "command": "guard"}

        def grouped(event="PreToolUse", matcher="Bash", **more):
            return {event: [{"matcher": matcher, "hooks": [{**hook, **more}]}]}

        def cursor(event="preToolUse", version=1, **more):
            return {"version": version, "hooks": {event: [{"command": "guard", "matcher": "Shell", **more}]}}
        runs, no = ["guard"], []
        table = (
            ("its own event", CLAUDE, {"hooks": grouped()}, runs),
            ("another harness's event name", CLAUDE, {"hooks": grouped("preToolUse")}, no),
            ("all hooks off", CLAUDE, {"hooks": grouped(), "disableAllHooks": True}, no),
            ("the switch set to on", CLAUDE, {"hooks": grouped(), "disableAllHooks": False}, runs),
            ("in the background", CLAUDE, {"hooks": grouped(**{"async": True})}, no),
            ("in the background, wakes the agent later", CLAUDE, {"hooks": grouped(asyncRewake=True)}, no),
            ("only on some commands", CLAUDE, {"hooks": grouped(**{"if": "Bash(git *)"})}, no),
            ("a prompt, not a command", CLAUDE, {"hooks": grouped(type="prompt")}, no),
            ("another tool", CLAUDE, {"hooks": grouped(matcher="Edit|Write")}, no),
            ("no hooks at all", CLAUDE, {}, no),
            ("its own event", CODEX, {"description": "x", "hooks": grouped(matcher="^Bash$"), "config": {"hooks": {"state": {"a": {"trusted_hash": "x"}}}}}, runs),
            ("another harness's event name", CODEX, {"hooks": grouped("preToolUse")}, no),
            ("a key Codex does not know", CODEX, {"hooks": grouped(), "disableAllHooks": False}, no),
            ("the feature off", CODEX, {"hooks": grouped(), "config": {"features": {"hooks": False}}}, no),
            ("the feature off by its old name", CODEX, {"hooks": grouped(), "config": {"features": {"codex_hooks": False}}}, no),
            ("one hook off", CODEX, {"hooks": grouped(), "config": {"hooks": {"state": {"a": {"enabled": False}}}}}, no),
            ("in the background", CODEX, {"hooks": grouped(**{"async": True})}, no),
            ("its own event", CURSOR, cursor(), runs),
            ("another harness's event name", CURSOR, cursor("PreToolUse"), no),
            ("an event Cursor does not know beside it", CURSOR, {"version": 1, "hooks": {**cursor()["hooks"], "PreToolUse": []}}, no),
            ("no version", CURSOR, {"hooks": cursor()["hooks"]}, no),
            ("a version below 1", CURSOR, cursor(version=0), no),
            ("its own event", ANTIGRAVITY, {"ours": {"enabled": True, **grouped(matcher="run_command")}}, runs),
            ("no switch given", ANTIGRAVITY, {"ours": grouped(matcher="run_command")}, runs),
            ("another harness's event name", ANTIGRAVITY, {"ours": grouped("preToolUse", "run_command")}, no),
            ("the entry off, another one on", ANTIGRAVITY, {"ours": {"enabled": False, **grouped(matcher="run_command")}, "other": {"enabled": True}}, no),
        )
        for what, harness, settings, expected in table:
            with self.subTest(what, template=harness.template):
                self.assertEqual(commands(harness, settings), expected)

    def test_which_tools_a_matcher_means(self):
        for matcher, expected in ((None, True), ("", True), ("*", True), ("Bash", True), ("Edit|Bash", True), ("Edit, Bash", True), ("Bas", False), ("BashOutput", False),
                                  ("^Bash$", True), ("Ba.*", True), ("^ash", False)):
            with self.subTest(matcher):
                self.assertEqual(matches(matcher, "Bash"), expected)

    def test_what_takes_the_extension_out_of_pi(self):
        for entry, expected in (("-extensions/refuse-pattern-kill", True), ("-./extensions/refuse-pattern-kill/index.ts", True), ("!**/refuse-*", True), ("!extensions/*", True),
                                ("+extensions/refuse-pattern-kill", False), ("extensions/refuse-pattern-kill", False), ("-extensions/goal", False)):
            with self.subTest(entry):
                self.assertEqual(pi_leaves_out({"extensions": [entry]}), expected)
        self.assertFalse(pi_leaves_out({}))


if __name__ == "__main__":
    unittest.main()
