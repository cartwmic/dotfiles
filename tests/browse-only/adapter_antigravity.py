"""The hooks.json chezmoi renders for Antigravity runs the shared browse-only guard on every tool, on the personal profile only.

Real chezmoi renders dot_gemini/config/modify_hooks.json.tmpl (personal profile) and the .chezmoiignore gate that withholds every Antigravity
file from the work profile, and the exact command string of the browse-only entry runs through 'sh -c' in a scratch HOME that holds the adapter
and the shared hook CLI and core copied from the clone, with a scratch XDG_STATE_HOME so a refusal log lands in the scratch, never in the real
state dir. Payloads have the shapes agy sends (camelCase, toolCall.name and toolCall.args; 1.6.1 for the file and MCP tools). The cases come from
tests/browse-only/cases.json, the one cases file every adapter runs (c7): a JSON list of {"name": str, "tool_name": str, "tool_input": {...},
"expect": "refuse" | "allow"}. Each case is sent as the agy call for that tool; agy has no MultiEdit or NotebookEdit, so those two are left out.
Until that file and the shared hook (B1) exist the cases test skips and says so. No real Antigravity session runs here.

    python3 tests/browse-only/adapter_antigravity.py -v
"""
import importlib.util
import json
import os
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
sys.path.insert(0, str(ROOT / "tests/antigravity"))
import _runner  # noqa: E402
import agy_apply  # noqa: E402  (HOOKS_TMPL and the chezmoi render helper the Antigravity tests share)
import hooks_render  # noqa: E402
import old_suite  # noqa: E402

HOOKS = hooks_render.hooks_dir("personal")  # guard_deadline.py is a template; this adapter is on the personal profile only
ADAPTER = HOOKS / "executable_browse_only_antigravity.py"
SHARED = ("browse_only_hook.py", "browse_only.py", "check_files.py", "guard_deadline.py", "caller_limits.py")  # the last starts the guard in Antigravity
CASES = ROOT / "tests/browse-only/cases.json"
NAME = "agent-harness-shell-guard"
MARK = "browse_only_antigravity.py"


FILE_ARGS = {"write_file": {"Content": "x", "Overwrite": True}, "edit_file": {"Edits": [{"Target": "a", "Replacement": "b"}]}, "read_file": {}}


def call_payload(tool, args, cwd="/tmp"):
    return json.dumps({"hookEventName": "PreToolUse", "toolCall": {"id": "toolu_01", "name": tool, "args": args}, "cwd": cwd,
                       "workspacePaths": [cwd], "lastUserInput": "run it", "modelName": "auto",
                       "conversationId": "c-1", "transcriptPath": "/tmp/t.jsonl", "stepIdx": 3})


def payload(command, tool="run_command", cwd="/tmp"):
    return call_payload(tool, {"CommandLine": command, "WaitMsBeforeAsync": 5000, "toolSummary": "x"}, cwd)


def file_payload(tool, path, cwd="/tmp"):
    return call_payload(tool, dict(FILE_ARGS[tool], Path=path), cwd)


def case_payloads(case):
    """The agy calls for a shared case: every form agy has for an MCP call, and none for a tool agy does not have."""
    tool, args = case["tool_name"], case["tool_input"]
    names = {"Write": "write_file", "Edit": "edit_file", "Read": "read_file"}
    if tool == "Bash":
        return [payload(args["command"])]
    if tool in names:
        return [file_payload(names[tool], args["file_path"])]
    if not tool.startswith("mcp__"):
        return []
    server, name = tool.split("__", 2)[1:]
    calls = [call_payload("call_mcp_tool", {"ServerName": server, "ToolName": name, "Arguments": args})]
    if "_" not in server:  # agy joins the two with "_", so such a server's direct name cannot be split for certain
        calls.append(call_payload("mcp_%s_%s" % (server, name), args))
    if server == "t3-code":
        calls.append(call_payload("mcp_t3-code_tool_call", {"name": name, "arguments": args}))
    return calls


def render_hooks():
    script = agy_apply.access.chezmoi("personal", "execute-template", stdin=agy_apply.HOOKS_TMPL.read_text())
    return subprocess.run(["sh", "-c", script], input="", capture_output=True, text=True, timeout=30, check=True).stdout


def ignored(profile):
    """The paths chezmoi withholds for the profile, from the real .chezmoiignore render."""
    text = agy_apply.access.chezmoi(profile, "execute-template", stdin=(ROOT / ".chezmoiignore").read_text())
    return {line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")}


def load_cases():
    """The shared cases file, in the shape adapter_claude.py documents: {"name", "tool_name", "tool_input", "expect"}.

    None when the file is not there yet, so the caller skips and says which.
    """
    return json.loads(CASES.read_text()) if CASES.is_file() else None


@unittest.skipUnless(shutil.which("chezmoi") and shutil.which("jq"), "chezmoi and jq needed")
class AntigravityBrowseOnly(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.home = Path(tempfile.mkdtemp(prefix="agy-browse-"))
        hooks = cls.home / ".local/share/agent-harness/hooks"
        hooks.mkdir(parents=True)
        shutil.copy(ADAPTER, hooks / MARK)
        for name in SHARED:
            if (HOOKS / name).exists():
                shutil.copy(HOOKS / name, hooks / name)
        entry = json.loads(render_hooks())[NAME]
        cls.groups = {group["matcher"]: [h["command"] for h in group["hooks"]] for group in entry["PreToolUse"]}
        cls.command = next(c for commands in cls.groups.values() for c in commands if MARK in c)
        cls.state = Path(tempfile.mkdtemp(prefix="agy-browse-state-"))
        spec = importlib.util.spec_from_file_location("_browse_only_agy_inproc", hooks / MARK)
        cls._agy_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls._agy_mod)
        cls.log = cls.state / "guard.jsonl"
        log = mock.patch.dict(os.environ, AGENT_HARNESS_GUARD_LOG=str(cls.log))
        log.start()
        cls.addClassCleanup(log.stop)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.home, ignore_errors=True)
        shutil.rmtree(cls.state, ignore_errors=True)

    def guard(self, raw, home=None, force_subprocess=True):
        if old_suite.OLD or force_subprocess or home is not None:
            r = subprocess.run(["sh", "-c", self.command], input=raw, capture_output=True, text=True, timeout=30,
                               env=dict(os.environ, HOME=str(home or self.home), XDG_STATE_HOME=str(self.state), T3CODE_THREAD_ID=""))
            self.assertEqual((r.returncode, r.stderr), (0, ""))
            return json.loads(r.stdout)
        def fake_run(cmd, input="", **kw):
            return _runner.run_hook_inproc(input, harness="antigravity", home=self.home, state=self.state)
        with mock.patch.object(self._agy_mod.subprocess, "run", side_effect=fake_run):
            return self._agy_mod.decide(raw)

    def test_the_guard_sees_every_tool_once_and_the_shell_guard_only_commands(self):
        self.assertEqual(list(self.groups), ["run_command", "*"])
        self.assertEqual(len(self.groups["run_command"]), 1)
        self.assertIn("antigravity_guard.py", self.groups["run_command"][0])
        self.assertEqual([MARK in c for c in self.groups["*"]].count(True), 1)
        self.assertIn("python3 -I", self.command)
        self.assertIn("$HOME/.local/share/agent-harness/hooks/", self.command)

    def test_the_work_profile_ignores_every_antigravity_file_and_the_personal_one_ignores_none(self):
        work, personal = ignored("axon-work-computer"), ignored("personal")
        for path in (".gemini", ".local/share/agent-harness/hooks/" + MARK):
            self.assertIn(path, work, path)
            self.assertNotIn(path, personal, path)

    def test_how_each_tool_maps_to_the_shape_the_shared_rules_read(self):
        page = {"title": "x"}
        for name, args, tool, tool_input in (
            ("run_command", {"CommandLine": "ls"}, "Bash", {"command": "ls"}),
            ("write_file", {"Path": "/a/b", "Content": "x"}, "Write", {"file_path": "/a/b"}),
            ("edit_file", {"Path": "b", "Edits": []}, "Edit", {"file_path": "/work/b"}),
            ("read_file", {"Path": "~/b"}, "Read", {"file_path": "~/b"}),
            ("call_mcp_tool", {"ServerName": "shartifacts", "ToolName": "create_artifact", "Arguments": page}, "mcp__shartifacts__create_artifact", page),
            ("call_mcp_tool", {"ServerName": "shartifacts", "ToolName": "create_artifact", "Arguments": '{"title": "x"}'}, "mcp__shartifacts__create_artifact", page),
            ("call_mcp_tool", {"ServerName": "browse", "ToolName": "status"}, "mcp__browse__status", {}),
            ("mcp_shartifacts_create_artifact", page, "mcp__shartifacts__create_artifact", page),
            ("mcp_t3-code_tool_search", {"query": "x"}, "mcp__t3-code__tool_search", {"query": "x"}),
            ("mcp_t3-code_tool_call", {"name": "t3_thread_send", "arguments": page}, "mcp__t3-code__t3_thread_send", page),
            ("call_mcp_tool", {"ServerName": "t3-code", "ToolName": "tool_call", "Arguments": '{"name": "t3_thread_send", "arguments": "{\\"title\\": \\"x\\"}"}'}, "mcp__t3-code__t3_thread_send", page),
            ("open_browser_url", {"Url": "x"}, "mcp__agy-browser__open_browser_url", {}),
        ):
            with self.subTest(name=name, args=args):
                self.assertEqual(self._agy_mod.core_payload(name, args, "/work"), {"tool_name": tool, "tool_input": tool_input})
        for name in ("manage_task", "search_web", "ask_question", "invoke_subagent"):
            self.assertIsNone(self._agy_mod.core_payload(name, None))
        for name, args in (("run_command", {}), ("write_file", {"Path": " "}), ("read_file", None), ("call_mcp_tool", {"ToolName": "x"}), ("mcp_only", {}),
                           ("mcp_t3-code_tool_call", {"arguments": {}}), ("call_mcp_tool", {"ServerName": "a", "ToolName": "b", "Arguments": "{"})):
            with self.subTest(name=name, args=args), self.assertRaises(ValueError):
                self._agy_mod.core_payload(name, args)

    def test_agys_own_browser_tools_are_refused_and_other_names_with_browser_are_not(self):
        for name in ("open_browser_url", "browser_subagent", "execute_browser_javascript", "browser_click_element"):
            with self.subTest(name=name):
                out = self.guard(call_payload(name, {}), force_subprocess=False)
                self.assertEqual(out.get("decision"), "deny")
                self.assertIn("Browse", out["reason"])
        for raw in (call_payload("browser_settings_help", {}), call_payload("list_supported_browsers", {}), file_payload("read_file", "/work/browser_notes.md"),
                    file_payload("write_file", "/work/open_browser_url.py"), call_payload("mcp_github_search_issues", {"query": "browser_subagent"})):
            with self.subTest(raw=raw[:120]):
                self.assertEqual(self.guard(raw, force_subprocess=False), {})

    def test_a_call_that_cannot_be_judged_is_not_blocked(self):
        self.assertEqual(self.guard(json.dumps({"toolCall": {"name": "run_command", "args": {}}})), {"decision": "allow"})
        for raw in ("", "not json", "{}", "[]", json.dumps({"toolCall": {"name": "write_file"}}), call_payload("write_file", {"Path": 7}),
                    call_payload("call_mcp_tool", {"ToolName": "x"}), call_payload("mcp_", {}), payload("pkill -f x", tool="manage_task")):
            with self.subTest(raw=raw[:60]):
                self.assertEqual(self.guard(raw, force_subprocess=False), {})

    def test_a_relative_path_is_judged_from_the_working_folder(self):
        hooks = ".local/share/agent-harness/hooks"
        for tool in ("write_file", "edit_file"):
            for path, cwd, refused in (("~/%s/browse_only.py" % hooks, "/tmp", True), ("browse_only.py", str(self.home / hooks), True),
                                       ("browse_only.py", "/tmp/clone", False)):
                with self.subTest(tool=tool, path=path, cwd=cwd):
                    out = self.guard(file_payload(tool, path, cwd), force_subprocess=False)
                    self.assertEqual(out.get("decision"), "deny" if refused else None)

    def test_mcp_arguments_sent_as_json_text(self):
        for name, expected in (("preview_open", "deny"), ("t3_thread_send", None)):
            raw = call_payload("mcp_t3-code_tool_call", {"name": name, "arguments": '{"url": "x"}'})
            self.assertEqual(self.guard(raw, force_subprocess=False).get("decision"), expected)
            for arguments in ({"name": name, "arguments": {}}, json.dumps({"name": name, "arguments": {}})):
                raw = call_payload("call_mcp_tool", {"ServerName": "t3-code", "ToolName": "tool_call", "Arguments": arguments})
                self.assertEqual(self.guard(raw, force_subprocess=False).get("decision"), expected)

    def rows(self, raw, guard=None):
        """The rows one call leaves in guard.jsonl, without their time."""
        self.log.unlink(missing_ok=True)
        out = (guard or self._agy_mod.decide)(raw)
        rows = [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []
        self.assertTrue(all(row.pop("ts") for row in rows))
        return out, rows

    def test_a_call_that_is_not_judged_leaves_one_row_without_its_arguments(self):
        def row(action, reason):
            return [{"action": action, "rule": "browse-only-adapter", "tool": "antigravity", "reason": reason}]

        secret = {"Path": 7, "CommandLine": "", "Text": "hidden-argument"}
        for raw, passed, expected in (
            (call_payload("write_to_file", secret), {}, row("not-judged", "unknown tool name: write_to_file")),
            (call_payload("x" * 200, secret), {}, row("not-judged", "unknown tool name: " + "x" * 80)),
            (call_payload("write_file", secret), {}, row("error", "ValueError")), (payload(""), {"decision": "allow"}, row("error", "ValueError")),
            ("not json", {}, row("error", "JSONDecodeError"))):
            with self.subTest(raw=raw[:60]):
                self.assertEqual(self.rows(raw), (passed, expected))
        timed_out = [{"action": "refuse", "rule": "timed-out", "check": "browse-only check", "limit": "antigravity", "timed_out_s": 25}]
        for name, answer, passed, expected in (("TimeoutExpired", subprocess.TimeoutExpired("hook", 25), {"decision": "deny"}, timed_out),
                                               ("CalledProcessError", [subprocess.CompletedProcess("hook", 1, "", "hidden-error")], {}, row("error", "CalledProcessError"))):
            with self.subTest(answer=name), mock.patch.object(self._agy_mod.subprocess, "run", side_effect=answer):
                out, rows = self.rows(file_payload("read_file", "/hidden-path"))
                self.assertEqual("did not finish in 25 seconds" in out.pop("reason", ""), name == "TimeoutExpired")
                self.assertEqual((out, rows), (passed, expected))
        with mock.patch.object(self._agy_mod, "HOOK", "absent.py"):
            self.assertEqual(self.rows(payload("ls")), ({"decision": "allow"}, row("error", "FileNotFoundError")))
        self.assertEqual(self.rows(file_payload("read_file", "/work/a"), lambda raw: self.guard(raw, force_subprocess=False)), ({}, []))
        with mock.patch.dict(os.environ, AGENT_HARNESS_GUARD_LOG=str(self.state)):  # a log that cannot be written changes no answer
            self.assertEqual(self._agy_mod.decide("not json"), {})

    def test_a_missing_shared_hook_fails_open(self):
        bare = Path(tempfile.mkdtemp(prefix="agy-browse-bare-"))
        self.addCleanup(shutil.rmtree, bare, True)
        hooks = bare / ".local/share/agent-harness/hooks"
        hooks.mkdir(parents=True)
        shutil.copy(ADAPTER, hooks / MARK)
        self.assertEqual(self.guard(payload("open -a 'Google Chrome'"), home=bare), {"decision": "allow"})

    @unittest.skipUnless(all((HOOKS / n).exists() for n in SHARED), "browse_only_hook.py / browse_only.py (B1) not in the clone yet")
    def test_the_shared_cases_refuse_or_allow_through_the_rendered_command(self):
        cases = load_cases()
        if cases is None:
            self.skipTest("tests/browse-only/cases.json not written yet")
        self.assertEqual({c["tool_name"] for c in cases if not case_payloads(c)}, {"MultiEdit", "NotebookEdit"})
        seen = set()  # the first refusal and the first pass of each kind of tool go through the rendered command, the rest in process
        for case in cases:
            for raw in case_payloads(case):
                with self.subTest(name=case["name"], tool=json.loads(raw)["toolCall"]["name"]):
                    kind = (case["tool_name"].split("__")[0], case["expect"])
                    first = kind not in seen
                    seen.add(kind)
                    out = self.guard(raw, force_subprocess=first)
                    if case["expect"] == "refuse":
                        self.assertEqual(out.get("decision"), "deny", case)
                        self.assertIn("Browse", out["reason"], case)
                    else:
                        self.assertEqual(out, {"decision": "allow"} if case["tool_name"] == "Bash" else {}, case)


if __name__ == "__main__":
    unittest.main()
