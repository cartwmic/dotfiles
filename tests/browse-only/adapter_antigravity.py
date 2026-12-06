"""The hooks.json chezmoi renders for Antigravity runs the shared browse-only guard beside the shell guard, on the personal profile only.

Real chezmoi renders dot_gemini/config/modify_hooks.json.tmpl (personal profile) and the .chezmoiignore gate that withholds every Antigravity
file from the work profile, and the exact command string of the browse-only entry runs through 'sh -c' in a scratch HOME that holds the adapter
and the shared hook CLI and core copied from the clone, with a scratch XDG_STATE_HOME so a refusal log lands in the scratch, never in the real
state dir. Payloads have the shape agy 1.5.20 sends (camelCase, toolCall.args.CommandLine). The refusal cases come from tests/browse-only/cases.json,
the one cases file every adapter runs (c7): a JSON list of {"name": str, "tool_name": str, "tool_input": {...}, "expect": "refuse" | "allow"}.
Only its Bash cases reach an Antigravity hook (agy shows a hook run_command alone), so the rest are skipped here and said so. Until that file
and the shared hook (B1) exist the cases test skips and says so. No real Antigravity
session is available: whether agy runs every hook of a PreToolUse array and blocks on the first exit 2 is taken from the shape its documented
hooks.json uses (the shell guard relies on the same), and is not proven here.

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
import old_suite  # noqa: E402

HOOKS = ROOT / "dot_local/share/agent-harness/hooks"
ADAPTER = HOOKS / "executable_browse_only_antigravity.py"
SHARED = ("browse_only_hook.py", "browse_only.py")
CASES = ROOT / "tests/browse-only/cases.json"
NAME = "agent-harness-shell-guard"
MARK = "browse_only_antigravity.py"


def payload(command, tool="run_command", cwd="/tmp"):
    return json.dumps({"hookEventName": "PreToolUse", "toolCall": {"id": "toolu_01", "name": tool, "args": {"CommandLine": command, "WaitMsBeforeAsync": 5000,
                       "toolSummary": "x"}}, "cwd": cwd, "workspacePaths": [cwd], "lastUserInput": "run it", "modelName": "auto",
                       "conversationId": "c-1", "transcriptPath": "/tmp/t.jsonl", "stepIdx": 3})


def render_hooks():
    script = agy_apply.access.chezmoi("personal", "execute-template", stdin=agy_apply.HOOKS_TMPL.read_text())
    return subprocess.run(["sh", "-c", script], input="", capture_output=True, text=True, timeout=30, check=True).stdout


def ignored(profile):
    """The paths chezmoi withholds for the profile, from the real .chezmoiignore render."""
    text = agy_apply.access.chezmoi(profile, "execute-template", stdin=(ROOT / ".chezmoiignore").read_text())
    return {line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")}


def load_cases():
    """The shared cases file, in the shape adapter_claude.py documents: {"name", "tool_name", "tool_input", "expect"}.

    Returns the Bash cases (the only ones an Antigravity hook can see), or None when the file is not there yet, so the caller skips and says which.
    """
    if not CASES.is_file():
        return None
    cases = json.loads(CASES.read_text())
    return [c for c in cases if isinstance(c, dict) and c.get("tool_name") == "Bash" and isinstance(c.get("tool_input", {}).get("command"), str)]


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
        cls.commands = [h["command"] for h in entry["PreToolUse"][0]["hooks"]]
        cls.command = next(c for c in cls.commands if MARK in c)
        cls.state = Path(tempfile.mkdtemp(prefix="agy-browse-state-"))
        spec = importlib.util.spec_from_file_location("_browse_only_agy_inproc", hooks / MARK)
        cls._agy_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls._agy_mod)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.home, ignore_errors=True)
        shutil.rmtree(cls.state, ignore_errors=True)

    def guard(self, raw, home=None, force_subprocess=True):
        if old_suite.OLD or force_subprocess or home is not None:
            r = subprocess.run(["sh", "-c", self.command], input=raw, capture_output=True, text=True, timeout=30,
                               env=dict(os.environ, HOME=str(home or self.home), XDG_STATE_HOME=str(self.state)))
            self.assertEqual((r.returncode, r.stderr), (0, ""))
            return json.loads(r.stdout)
        def fake_run(cmd, input="", **kw):
            return _runner.run_hook_inproc(input, harness="antigravity", home=self.home, state=self.state)
        with mock.patch.object(self._agy_mod.subprocess, "run", side_effect=fake_run):
            try:
                return self._agy_mod.decide(raw)
            except Exception:
                return {"decision": "allow"}

    def test_the_rendered_entry_sits_beside_the_shell_guard_on_run_command(self):
        group = json.loads(render_hooks())[NAME]["PreToolUse"][0]
        self.assertEqual(group["matcher"], "run_command")
        self.assertIn("antigravity_guard.py", self.commands[0])
        self.assertIn(MARK, self.commands[1])
        self.assertIn("python3 -I", self.command)
        self.assertIn("$HOME/.local/share/agent-harness/hooks/", self.command)

    def test_the_work_profile_ignores_every_antigravity_file_and_the_personal_one_ignores_none(self):
        work, personal = ignored("axon-work-computer"), ignored("personal")
        for path in (".gemini", ".local/share/agent-harness/hooks/" + MARK):
            self.assertIn(path, work, path)
            self.assertNotIn(path, personal, path)

    def test_garbage_another_tool_and_a_missing_command_are_allowed(self):
        self.assertEqual(self.guard("not json"), {"decision": "allow"})
        self.assertEqual(self.guard("{}"), {"decision": "allow"})
        self.assertEqual(self.guard(json.dumps({"toolCall": {"name": "run_command", "args": {}}})), {"decision": "allow"})
        self.assertEqual(self.guard(payload("pkill -f x", tool="view_file")), {"decision": "allow"})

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
        self.assertTrue(cases, "cases.json holds no Bash case; an Antigravity hook sees run_command alone")
        seen_expect = set()
        for case in cases:
            with self.subTest(name=case.get("name", case["tool_input"]["command"])):
                first = case["expect"] not in seen_expect
                seen_expect.add(case["expect"])
                out = self.guard(payload(case["tool_input"]["command"]), force_subprocess=first)
                if case["expect"] == "refuse":
                    self.assertEqual(out["decision"], "deny", case)
                    self.assertIn("Browse", out["reason"], case)
                else:
                    self.assertEqual(out, {"decision": "allow"}, case)


if __name__ == "__main__":
    unittest.main()
