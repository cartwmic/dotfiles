"""Artifact gate translation for Cursor, Pi and Codex."""
import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shartifact-vouch"))
import hooks_render  # noqa: E402
import inproc  # noqa: E402
import old_suite  # noqa: E402
import support  # noqa: E402

HOOKS = hooks_render.hooks_dir("personal")
ADAPTER = HOOKS / "executable_vouch_adapter.py"
CLOSEOUT = "closeout for the change"
_ADAPTER_CONTRACT_RAN = False


class AdapterBase(unittest.TestCase):
    def setUp(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = self.work = Path(tmp.name)
        self.server = support.FakeShartifacts()
        self.addCleanup(self.server.close)
        self.vouched = self.dir / "vouched.txt"
        self.vouched.write_text("")
        self.vouch = support.write_fake_vouch(self.dir)

    def run_adapter(self, harness, payload, raw=None, **env):
        global _ADAPTER_CONTRACT_RAN
        run_env = dict(os.environ, **dict({"SHARTIFACT_VOUCH_BIN": str(self.vouch), "SHARTIFACT_API_URL": self.server.url, "FAKE_VOUCHED": str(self.vouched), "SHARTIFACT_VOUCH_TIMEOUT": "10", "HOME": str(self.dir)}, **env))
        text_in = raw if raw is not None else json.dumps(payload)
        if old_suite.OLD or not _ADAPTER_CONTRACT_RAN:
            _ADAPTER_CONTRACT_RAN = True
            return subprocess.run([sys.executable, "-I", str(ADAPTER), "--harness", harness], input=text_in,
                                  capture_output=True, text=True, timeout=90, env=run_env, cwd=self.work)
        return inproc.run_script(ADAPTER, "--harness", harness, input=text_in, env=run_env, cwd=self.work)

    def vouched_file(self, text="# Closeout\nall done\n"):
        path = self.dir / "closeout.md"
        path.write_text(text)
        self.vouched.write_text(support.sha(text.encode()) + "\n")
        return path, text

    def unvouched_create(self):
        return {"title": CLOSEOUT, "kind": "markdown", "content": "# Closeout\nnot vouched\n"}


class VouchGate(AdapterBase):
    def test_cursor_unvouched_signoff_via_mcp_tool_name_without_a_server_is_denied(self):
        r = self.run_adapter("cursor", {"tool_name": "MCP:create_artifact", "tool_input": self.unvouched_create(), "cwd": str(self.work)})
        self.assertEqual(json.loads(r.stdout)["permission"], "deny")
        self.assertIn("vouched", r.stdout)

    def test_cursor_call_dynamic_tool_with_dict_or_json_string_arguments(self):
        for arguments in (self.unvouched_create(), json.dumps(self.unvouched_create())):
            r = self.run_adapter("cursor", {"tool_name": "CallDynamicTool", "tool_input": {"namespace": "shartifacts", "toolName": "create_artifact", "arguments": arguments}, "cwd": str(self.work)})
            self.assertEqual(json.loads(r.stdout)["permission"], "deny", arguments)

    def test_cursor_unreadable_arguments_on_a_publish_fail_closed(self):
        r = self.run_adapter("cursor", {"tool_name": "CallDynamicTool", "tool_input": {"namespace": "shartifacts", "toolName": "create_artifact", "arguments": "{broken"}, "cwd": str(self.work)})
        self.assertEqual(json.loads(r.stdout)["permission"], "deny")

    def test_a_vouched_closeout_passes_and_a_draft_passes(self):
        path, text = self.vouched_file()
        vouched = {"title": CLOSEOUT, "kind": "markdown", "content": support_marker(path, text)}
        self.assertEqual(self.run_adapter("codex", {"tool_name": "mcp__shartifacts__create_artifact", "tool_input": vouched, "cwd": str(self.work)}).returncode, 0)
        old = dict(self.unvouched_create(), title="[DRAFT] " + CLOSEOUT)
        self.assertEqual(self.run_adapter("codex", {"tool_name": "mcp__shartifacts__create_artifact", "tool_input": old, "cwd": str(self.work)}).returncode, 2)
        draft = dict(self.unvouched_create(), title="[UNVOUCHED] " + CLOSEOUT)
        self.assertEqual(self.run_adapter("codex", {"tool_name": "mcp__shartifacts__create_artifact", "tool_input": draft, "cwd": str(self.work)}).returncode, 0)

    def test_codex_and_pi_deny_an_unvouched_closeout_with_exit_2(self):
        for harness in ("codex", "pi"):
            r = self.run_adapter(harness, {"tool_name": "mcp__shartifacts__create_artifact", "tool_input": self.unvouched_create(), "cwd": str(self.work)})
            self.assertEqual(r.returncode, 2, harness)
            self.assertIn("vouch", r.stderr)

    def test_plane_page_writes_are_denied_and_reads_pass(self):
        write = self.run_adapter("pi", {"tool_name": "mcp__plane__page", "tool_input": {"action": "create"}, "cwd": str(self.work)})
        self.assertEqual(write.returncode, 2)
        self.assertIn("Plane is Work Items & Boards only", write.stderr)
        self.assertEqual(self.run_adapter("pi", {"tool_name": "mcp__plane__page", "tool_input": {"action": "list"}, "cwd": str(self.work)}).returncode, 0)
        cursor = self.run_adapter("cursor", {"tool_name": "MCP:page", "tool_input": {"action": "create"}, "cwd": str(self.work)})
        self.assertEqual(json.loads(cursor.stdout)["permission"], "deny")

    def test_a_vouch_gate_crash_on_a_publish_is_a_refusal_but_not_on_a_shell_command(self):
        env = {"SHARTIFACT_VOUCH_BIN": str(self.dir / "no-vouch")}
        r = self.run_adapter("codex", {"tool_name": "mcp__shartifacts__create_artifact", "tool_input": self.unvouched_create(), "cwd": str(self.work)}, **env)
        self.assertEqual(r.returncode, 2)
        self.assertEqual(self.run_adapter("codex", {"tool_name": "Bash", "tool_input": {"command": "ls"}, "cwd": str(self.work)}, **env).returncode, 0)

    def test_a_gate_script_that_exits_1_on_a_publish_is_a_refusal(self):
        import shutil
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "hooks"
            shutil.copytree(HOOKS, folder, ignore=shutil.ignore_patterns("__pycache__"))
            (folder / "shartifact_vouch_gate.py").write_text("import sys\nsys.exit(1)\n")
            payload = {"tool_name": "mcp__shartifacts__create_artifact", "tool_input": self.unvouched_create(), "cwd": str(self.work)}
            env = dict(os.environ, HOME=str(self.dir))
            r = subprocess.run([sys.executable, "-I", str(folder / "executable_vouch_adapter.py"), "--harness", "codex"], input=json.dumps(payload), capture_output=True, text=True, env=env, cwd=self.work, timeout=60)
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn("refused", r.stderr)

    def test_a_missing_gate_script_blocks_publishing_but_allows_shell_reads(self):
        import shutil
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "hooks"
            shutil.copytree(HOOKS, folder, ignore=shutil.ignore_patterns("__pycache__"))
            (folder / "shartifact_vouch_gate.py").unlink()
            payload = {"tool_name": "Bash", "tool_input": {"command": "ls"}, "cwd": str(self.work)}
            r = subprocess.run([sys.executable, "-I", str(folder / "executable_vouch_adapter.py"), "--harness", "codex"], input=json.dumps(payload), capture_output=True, text=True,
                               env=dict(os.environ, HOME=str(self.dir)), cwd=self.work, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)

            for harness, tool in (("codex", "mcp__shartifacts__create_artifact"), ("pi", "mcp__shartifacts__update_artifact"),
                                  ("cursor", "MCP:create_artifact")):
                payload = {"tool_name": tool, "tool_input": self.unvouched_create()}
                r = subprocess.run([sys.executable, "-I", str(folder / ADAPTER.name), "--harness", harness],
                                   input=json.dumps(payload), capture_output=True, text=True, env=dict(os.environ, HOME=tmp))
                if harness == "cursor":
                    self.assertEqual(json.loads(r.stdout)["permission"], "deny")
                else:
                    self.assertEqual(r.returncode, 2)
                    self.assertIn("shartifact_vouch_gate.py", r.stderr)


def support_marker(path, text):
    return "<!-- vouched-file: %s -->\n%s" % (path, text)


if __name__ == "__main__":
    unittest.main()
