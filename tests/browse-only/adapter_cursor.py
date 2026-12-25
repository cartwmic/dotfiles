"""dot_cursor/modify_hooks.json.tmpl wires the browse-only guard (one preToolUse entry whose matcher covers Shell, Read
and Cursor's two MCP tool shapes) into ~/.cursor/hooks.json on both desktop profiles, and is idempotent. The
rendered entry's command is run against the shared cases file with a scratch HOME and XDG_STATE_HOME: a refusal prints
{"permission": "deny", ...} and exits 0, everything else prints nothing and exits 1 (Cursor reads that as "hook failed,
action proceeds"; the guard never answers allow). Real chezmoi and jq, no real HOME, no browser.

tests/browse-only/cases.json (owned by the core step) is a JSON list of cases
    {"name": str, "tool_name": str, "tool_input": {...}, "expect": "refuse" | "allow"}
with tool_name in the Claude shape the core decides (Bash, Read, Write, Edit, mcp__<server>__<tool>). Every adapter module
in this directory runs the same file. Cursor cannot see Claude's tool names, so each case is translated into Cursor's
payload shape (cursor.com/docs/hooks): Bash becomes Shell with the command in tool_input, Read, Write and Edit keep their
names, and an mcp__<server>__<tool> call becomes Cursor's deferred MCP shape CallDynamicTool with the server in
tool_input.namespace. Codex sees Bash only; Claude and Pi see the cases as they are.

Hook-path substitution, documented: the rendered command runs
    python3 -I "$HOME/.cursor/hooks/browse_only_guard.py"
with $HOME expanded when the hook runs. The test points HOME at a scratch dir, copies the clone's adapter to
<scratch>/.cursor/hooks/browse_only_guard.py - exactly where chezmoi deploys dot_cursor/hooks/executable_browse_only_guard.py -
and copies the clone's hook scripts into <scratch>/.local/share/agent-harness/hooks/ - exactly where chezmoi deploys
dot_local/share/agent-harness/hooks/*. XDG_STATE_HOME points at a second scratch dir, so the refusal log lands outside the
real home.
"""
import functools
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT / "tests/support"))
import _runner  # noqa: E402
import old_suite  # noqa: E402
HOOKS_TMPL = ROOT / "dot_cursor/modify_hooks.json.tmpl"
ADAPTER = ROOT / "dot_cursor/hooks/executable_browse_only_guard.py"
MATCHER = "^(Shell|Read|MCP:.*|CallDynamicTool)$"
MATCHER_BEFORE = "^(Shell|Read|Write|Edit|MCP:.*|CallDynamicTool)$"  # until 2026-12-24
MATCHED = ["Shell", "Read", "MCP:preview_open", "MCP:rea__inspect_web_page", "CallDynamicTool"]
UNMATCHED = ["Glob", "Task", "Write", "Edit"]
PROFILES = ("personal", "axon-work-computer")


@functools.lru_cache(maxsize=None)
def render(profile):
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "chezmoi.yaml"
        cfg.write_text(json.dumps({"data": {"profile": profile, "hub": {"enabled": False}}}))
        r = subprocess.run(["chezmoi", "--source", str(ROOT), "--config", str(cfg), "--config-format", "yaml", "execute-template"],
                           input=HOOKS_TMPL.read_text(), capture_output=True, text=True, timeout=120, env=dict(os.environ, HOME=tmp))
    assert r.returncode == 0, r.stderr
    return r.stdout


def rendered_hooks(profile):
    r = subprocess.run(["sh", "-c", render(profile)], input="", capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def browse_guards(hooks_json):
    return [(e.get("matcher"), e["command"]) for e in hooks_json.get("hooks", {}).get("preToolUse", [])
            if "cursor/hooks/browse_only_guard.py" in e.get("command", "")]


# Cursor's hook sees these Claude-shaped tools (Bash arrives as Shell). MultiEdit and NotebookEdit are Claude Code tools Cursor does not
# have, so a case that names one is not replayed here (the Claude adapter replays it).
CURSOR_REACHABLE = ("Bash", "Read", "Write", "Edit")


def reaches_cursor(case):
    return case["tool_name"] in CURSOR_REACHABLE or case["tool_name"].startswith("mcp__")


def cursor_payload(case):
    """A Claude-shaped case translated into Cursor's preToolUse payload shape."""
    tool, tool_input = case["tool_name"], case["tool_input"]
    if tool == "Bash":
        return {"tool_name": "Shell", "tool_input": {"command": tool_input.get("command", ""), "cwd": "/tmp"}}
    if tool.startswith("mcp__"):
        server, _, name = tool[len("mcp__"):].rpartition("__")
        if server:
            return {"tool_name": "CallDynamicTool", "tool_input": {"namespace": server, "toolName": name, "arguments": tool_input}}
        return {"tool_name": "MCP:" + tool[len("mcp__"):], "tool_input": tool_input}
    return {"tool_name": tool, "tool_input": tool_input}


@unittest.skipUnless(shutil.which("chezmoi") and shutil.which("jq"), "chezmoi and jq needed")
class CursorAdapterWiring(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rendered = {profile: rendered_hooks(profile) for profile in PROFILES}

    def test_both_profiles_get_exactly_one_browse_guard_with_the_right_matcher(self):
        for profile, hooks in self.rendered.items():
            with self.subTest(profile=profile):
                guards = browse_guards(hooks)
                self.assertEqual(len(guards), 1, guards)
                self.assertEqual(guards[0][0], MATCHER)
                self.assertIn("browse_only_guard.py", guards[0][1])

    def test_the_matcher_matches_each_covered_tool_shape_and_not_other_tools(self):
        # Cursor applies the matcher as a regex against the tool name (cursor.com/docs/hooks).
        for profile in PROFILES:
            matcher = browse_guards(self.rendered[profile])[0][0]
            with self.subTest(profile=profile):
                for name in MATCHED:
                    self.assertIsNotNone(re.fullmatch(matcher, name), name)
                for name in UNMATCHED:
                    self.assertIsNone(re.fullmatch(matcher, name), name)

    def test_the_shell_guard_entry_is_still_there_alongside_it(self):
        for profile, hooks in self.rendered.items():
            with self.subTest(profile=profile):
                shell = [e for e in hooks["hooks"]["preToolUse"] if "cursor/hooks/shell_guard.py" in e.get("command", "")]
                self.assertEqual(len(shell), 1, shell)
                self.assertEqual(shell[0]["matcher"], "Shell")

    def test_a_file_with_the_entry_for_file_edits_gets_the_new_one_in_its_place(self):
        for profile, now in self.rendered.items():
            with self.subTest(profile=profile):
                before = json.loads(json.dumps(now).replace(MATCHER, MATCHER_BEFORE))
                self.assertEqual([m for m, _ in browse_guards(before)], [MATCHER_BEFORE])
                r = subprocess.run(["sh", "-c", render(profile)], input=json.dumps(before), capture_output=True, text=True, timeout=30)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(json.loads(r.stdout), now)

    def test_a_reapply_of_the_rendered_script_does_not_duplicate_the_browse_guard(self):
        for profile in PROFILES:
            with self.subTest(profile=profile):
                r = subprocess.run(["sh", "-c", render(profile)], input=json.dumps(self.rendered[profile]),
                                   capture_output=True, text=True, timeout=30)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(browse_guards(json.loads(r.stdout)), browse_guards(self.rendered[profile]))


@unittest.skipUnless(shutil.which("chezmoi") and shutil.which("jq"), "chezmoi and jq needed")
class CursorAdapterCases(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        for profile in PROFILES:
            home = cls.tmp / ("home-" + profile)
            (home / ".cursor/hooks").mkdir(parents=True)
            shutil.copy(ADAPTER, home / ".cursor/hooks/browse_only_guard.py")
            deployed = home / ".local/share/agent-harness/hooks"
            deployed.mkdir(parents=True)
            for name in ("browse_only_hook.py", "browse_only.py"):
                shutil.copy(_runner.hook_of(profile).with_name(name), deployed / name)
            (cls.tmp / ("state-" + profile)).mkdir(parents=True)

        spec = importlib.util.spec_from_file_location("_browse_only_guard_inproc", ADAPTER)
        cls._guard_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls._guard_mod)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def run_guard(self, profile, payload, force_subprocess=False):
        raw = json.dumps(payload)
        home = self.tmp / ("home-" + profile)
        state = self.tmp / ("state-" + profile)
        if old_suite.OLD or force_subprocess:
            command = 'python3 -I "$HOME/.cursor/hooks/browse_only_guard.py"'
            return subprocess.run(["sh", "-c", command], input=raw, capture_output=True, text=True, timeout=30,
                                  env=dict(os.environ, HOME=str(home), XDG_STATE_HOME=str(state)))
        old_home = os.environ.get("HOME")
        old_state = os.environ.get("XDG_STATE_HOME")
        try:
            os.environ["HOME"] = str(home)
            os.environ["XDG_STATE_HOME"] = str(state)
            try:
                answer = self._guard_mod.decide(raw)
            except Exception:
                return subprocess.CompletedProcess([str(ADAPTER)], 1, "", "")
        finally:
            if old_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = old_home
            if old_state is None:
                os.environ.pop("XDG_STATE_HOME", None)
            else:
                os.environ["XDG_STATE_HOME"] = old_state
        if answer is None:
            return subprocess.CompletedProcess([str(ADAPTER)], 1, "", "")
        return subprocess.CompletedProcess([str(ADAPTER)], 0, json.dumps(answer) + "\n", "")

    def test_the_rendered_guard_denies_and_passes_the_shared_cases(self):
        for profile in PROFILES:
            seen_expect = set()
            for case in filter(reaches_cursor, _runner.cases(profile=profile)):
                with self.subTest(profile=profile, case=case.get("name", case)):
                    first = case["expect"] not in seen_expect
                    seen_expect.add(case["expect"])
                    r = self.run_guard(profile, cursor_payload(case), force_subprocess=first)
                    if case["expect"] == "refuse":
                        self.assertEqual((r.returncode, r.stderr), (0, ""), r.stdout + r.stderr)
                        answer = json.loads(r.stdout)
                        self.assertEqual(answer["permission"], "deny", answer)
                        self.assertIn("Browse", answer["user_message"])
                        self.assertEqual(answer["user_message"], answer["agent_message"])
                    else:
                        self.assertEqual(case["expect"], "allow", case.get("expect"))
                        self.assertEqual((r.returncode, r.stdout, r.stderr), (1, "", ""))

    def test_a_direct_mcp_call_is_decided_the_same_way(self):
        # Cursor also names a direct MCP call MCP:<tool>; the adapter maps it to the mcp__ form the core decides by name.
        cases = [c for c in _runner.cases() if c["tool_name"].startswith("mcp__")]
        self.assertTrue(cases, "cases.json holds no mcp__ case to translate")
        for case in cases:
            with self.subTest(case=case.get("name", case)):
                direct = {"tool_name": "MCP:" + case["tool_name"][len("mcp__"):], "tool_input": case["tool_input"]}
                r = self.run_guard("personal", direct)
                if case["expect"] == "refuse":
                    self.assertEqual(json.loads(r.stdout)["permission"], "deny", r.stdout + r.stderr)
                else:
                    self.assertEqual((r.returncode, r.stdout), (1, ""), r.stdout + r.stderr)

    def test_a_direct_mcp_call_with_no_server_name_is_decided_by_its_tool_name(self):
        # What Cursor really sends: MCP:<tool>, no server. Browser-driving tool names are refused; Browse's own are not.
        for tool in ("preview_open", "browser_navigate", "navigate_page", "inspect_web_page", "launch_browser", "evaluate_script"):
            with self.subTest(tool=tool):
                r = self.run_guard("personal", {"tool_name": "MCP:" + tool, "tool_input": {}})
                self.assertEqual(json.loads(r.stdout)["permission"], "deny", r.stdout + r.stderr)
        for tool in ("execute", "status", "tabs", "t3_ping"):
            with self.subTest(tool=tool):
                r = self.run_guard("personal", {"tool_name": "MCP:" + tool, "tool_input": {}})
                self.assertEqual((r.returncode, r.stdout), (1, ""), r.stdout + r.stderr)

    def test_a_broken_guard_deadline_helper_keeps_a_completed_refusal(self):
        broken_home = self.tmp / "home-broken-gd"
        (broken_home / ".cursor/hooks").mkdir(parents=True)
        shutil.copy(ADAPTER, broken_home / ".cursor/hooks/browse_only_guard.py")
        deployed = broken_home / ".local/share/agent-harness/hooks"
        deployed.mkdir(parents=True)
        for name in ("browse_only_hook.py", "browse_only.py"):
            shutil.copy(_runner.hook_of("personal").with_name(name), deployed / name)
        (deployed / "guard_deadline.py").write_text("def broken(:\n")
        r = subprocess.run([sys.executable, "-I", "-B", str(broken_home / ".cursor/hooks/browse_only_guard.py")],
                           input=json.dumps({"tool_name": "Shell", "tool_input": {"command": "open -a 'Google Chrome' https://x"}}),
                           capture_output=True, text=True, timeout=30,
                           env=dict(os.environ, HOME=str(broken_home), XDG_STATE_HOME=str(self.tmp / "state-personal")))
        self.assertEqual((r.returncode, r.stderr), (0, ""), r.stdout + r.stderr)
        self.assertEqual(json.loads(r.stdout)["permission"], "deny")


class CursorPayloadMapping(unittest.TestCase):
    """The adapter's pure payload mapping, imported straight from the deployed file."""

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("browse_only_guard", ADAPTER)
        cls.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.mod)

    def test_each_cursor_shape_maps_to_the_form_the_core_reads(self):
        self.assertEqual(self.mod.core_payload({"tool_name": "Shell", "tool_input": {"command": "ls", "cwd": "/x"}}),
                         {"tool_name": "Bash", "tool_input": {"command": "ls", "cwd": "/x"}})
        self.assertEqual(self.mod.core_payload({"tool_name": "Read", "tool_input": {"file_path": "/x"}}),
                         {"tool_name": "Read", "tool_input": {"file_path": "/x"}})
        self.assertEqual(self.mod.core_payload({"tool_name": "MCP:preview_open", "tool_input": {"url": "x"}}),
                         {"tool_name": "mcp__preview_open", "tool_input": {"url": "x"}})
        self.assertEqual(self.mod.core_payload({"tool_name": "CallDynamicTool",
                                                "tool_input": {"namespace": "rea", "toolName": "inspect_web_page", "arguments": {"url": "x"}}}),
                         {"tool_name": "mcp__rea__inspect_web_page", "tool_input": {"url": "x"}})

    def test_everything_else_is_not_decided(self):
        for payload in ({}, {"tool_name": "Glob", "tool_input": {}}, {"tool_name": "Write", "tool_input": {"file_path": "/x"}}, {"tool_name": "Edit", "tool_input": {"file_path": "/x"}}, {"tool_name": "CallDynamicTool", "tool_input": {}},
                        {"tool_name": "CallDynamicTool", "tool_input": {"namespace": "rea"}}, "not json", [1]):
            self.assertIsNone(self.mod.core_payload(payload), payload)


if __name__ == "__main__":
    unittest.main()
