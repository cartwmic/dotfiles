"""The two Slice 4 hook commands of the Codex seat hooks file, run the way Codex runs a hook: `sh -c <command>` with the seat's HOME and the
Codex payload on stdin (AGENT-41 run 4, Slice 4). Each must answer with the native deny itself when its program is missing, fails or
cannot run. A silent allow, or the program's own native deny, passes through unchanged. The programs are installed copies in a scratch
home. This is offline: how Codex itself handles these answers is probe-tested elsewhere and stays OPEN until a seat exercises it.
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TEMPLATES = REPO / ".chezmoitemplates"
SHARE = REPO / "dot_local/share/agent-harness"
ADAPTER_CMD = (TEMPLATES / "codex_adapter_gate_command").read_text(encoding="utf-8")
PROTECT_CMD = (TEMPLATES / "codex_protect_command").read_text(encoding="utf-8")
ADAPTER_DENY = "the shartifact gate could not run, so the call is refused"
PROTECT_DENY = "the protect hook could not run, so the call is refused"


def deny(reason):
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}}


def payload(tool_name, tool_input):
    return json.dumps({"hook_event_name": "PreToolUse", "tool_name": tool_name, "tool_input": tool_input, "cwd": "/tmp"})


class HookCommands(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.empty_path = self.root / "empty-bin"
        self.empty_path.mkdir()

    def run_command(self, command, stdin_text, path=None):
        env = {"HOME": str(self.home), "PATH": os.environ.get("PATH", "/usr/bin:/bin") if path is None else path}
        proc = subprocess.run(["/bin/sh", "-c", command], input=stdin_text, capture_output=True, text=True, timeout=120, env=env)
        return proc.returncode, proc.stdout, proc.stderr

    def install(self):
        """The installed layout: the adapter in .local/bin, the hooks and the seats folder in .local/share/agent-harness. Returns the adapter path."""
        share = self.home / ".local/share/agent-harness"
        shutil.copytree(SHARE / "seats", share / "seats", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(SHARE / "hooks", share / "hooks", ignore=shutil.ignore_patterns("__pycache__"))
        (self.home / ".local/bin").mkdir(parents=True)
        adapter = self.home / ".local/bin/codex-hook-adapter"
        shutil.copyfile(REPO / "dot_local/bin/executable_codex-hook-adapter", adapter)
        os.chmod(adapter, 0o755)
        return adapter

    def test_the_adapter_command_denies_natively_when_the_adapter_is_missing(self):
        code, out, _ = self.run_command(ADAPTER_CMD, payload("Bash", {"command": "echo hi"}))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), deny(ADAPTER_DENY))

    def test_the_adapter_command_denies_natively_when_the_adapter_is_not_executable(self):
        adapter = self.install()
        os.chmod(adapter, 0o644)
        code, out, _ = self.run_command(ADAPTER_CMD, payload("Bash", {"command": "echo hi"}))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), deny(ADAPTER_DENY))

    def test_the_adapter_command_denies_when_the_adapter_fails_after_printing(self):
        adapter = self.install()
        adapter.write_text("#!/bin/sh\nprintf 'half an answer'\nexit 3\n", encoding="utf-8")
        code, out, _ = self.run_command(ADAPTER_CMD, payload("Bash", {"command": "echo hi"}))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), deny(ADAPTER_DENY))

    def test_the_adapter_command_passes_a_silent_allow_through(self):
        self.install()
        code, out, err = self.run_command(ADAPTER_CMD, payload("Bash", {"command": "echo hi"}))
        self.assertEqual((code, out), (0, ""), err)

    def test_the_adapter_command_passes_the_gates_native_deny_through(self):
        self.install()
        kill_switch = self.home / ".config/agent-harness/disable-shartifact-vouch"
        code, out, err = self.run_command(ADAPTER_CMD, payload("Edit", {"file_path": str(kill_switch)}))
        self.assertEqual(code, 0, err)
        self.assertIn("the vouch kill switch is the operator's", json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"])

    def test_the_protect_command_denies_natively_when_python_is_missing(self):
        self.install()
        code, out, _ = self.run_command(PROTECT_CMD, payload("Bash", {"command": "echo hi"}), path=str(self.empty_path))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), deny(PROTECT_DENY))

    def test_the_protect_command_denies_natively_when_the_hook_is_missing(self):
        code, out, _ = self.run_command(PROTECT_CMD, payload("Bash", {"command": "echo hi"}))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), deny(PROTECT_DENY))

    def test_the_protect_command_passes_a_silent_allow_through(self):
        self.install()
        code, out, err = self.run_command(PROTECT_CMD, payload("Bash", {"command": "echo hi"}))
        self.assertEqual((code, out), (0, ""), err)

    def test_the_protect_command_passes_the_hooks_own_native_deny_through(self):
        self.install()
        table = self.home / ".config/agent-harness/seat-models.json"
        code, out, err = self.run_command(PROTECT_CMD, payload("Write", {"file_path": str(table)}))
        self.assertEqual(code, 0, err)
        body = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(body["permissionDecision"], "deny")
        self.assertIn("touches a protected path", body["permissionDecisionReason"])


if __name__ == "__main__":
    unittest.main()
