"""The Cursor hook file registers the comment-sync and shartifacts vouch adapter on the personal profile only.

Real chezmoi renders dot_cursor/modify_hooks.json.tmpl and the script runs under sh. Personal holds one preToolUse entry
(`comment_sync_adapter.py --harness cursor`) and one beforeSubmitPrompt entry (`--event inject`); the work profile holds nothing of it, and its render
does not depend on the personal-only blocks of the template. The exact command strings run through `sh -c` in a scratch HOME that holds the deployed adapter.

    python3 tests/cursor/test_comment_sync_adapter_hooks.py -v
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
sys.path.insert(0, str(ROOT / "tests/shx"))
import test_agent_access as access  # noqa: E402  (the chezmoi helper, with the local data keys the work profile needs)

HOOKS_TMPL = ROOT / "dot_cursor/modify_hooks.json.tmpl"
ADAPTER = ROOT / "dot_local/share/agent-harness/hooks/executable_comment_sync_adapter.py"
BASE = 'python3 -I "$HOME/.local/share/agent-harness/hooks/comment_sync_adapter.py" --harness cursor'
GATE_COMMAND = BASE
INJECT_COMMAND = BASE + " --event inject"
MATCHER = "^(Shell|Write|Edit|MCP:(create_artifact|update_artifact|page)|CallDynamicTool)$"
FOREIGN = {
    "version": 1,
    "theme": "keep-me",
    "hooks": {
        "preToolUse": [{"command": "/opt/team/lint.sh", "matcher": "Write"}],
        "beforeSubmitPrompt": [{"command": "/opt/team/prompt-log.sh"}],
        "sessionStart": [{"command": "/opt/team/start.sh"}],
    },
}


def render(template_text, profile, existing=""):
    script = access.chezmoi(profile, "execute-template", stdin=template_text)
    done = subprocess.run(["sh", "-c", script], input=existing, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stdout


def without_personal_comment_sync(text):
    """The template with every personal-only block that holds the adapter cut out, and template comments dropped."""
    text = re.sub(r"\{\{-?\s*/\*.*?\*/\s*-?\}\}", "", text, flags=re.S)
    return re.sub(r'\{\{-?\s*if eq \.profile "personal"\s*-?\}\}.*?\{\{-?\s*end\s*-?\}\}',
                  lambda m: "" if "comment_sync" in m.group(0) else m.group(0), text, flags=re.S)


def ours(doc, event):
    return [h for h in doc.get("hooks", {}).get(event, []) if "comment_sync_adapter.py" in h.get("command", "")]


@unittest.skipUnless(shutil.which("chezmoi") and shutil.which("jq"), "chezmoi and jq needed")
class CursorCommentSyncHooks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpl = HOOKS_TMPL.read_text()
        cls.personal_text = render(cls.tmpl, "personal")
        cls.personal = json.loads(cls.personal_text)
        cls.work_text = render(cls.tmpl, "axon-work-computer")

    def test_personal_has_one_pretooluse_entry_with_the_exact_command(self):
        entries = ours(self.personal, "preToolUse")
        self.assertEqual(entries, [{"command": GATE_COMMAND, "matcher": MATCHER, "timeout": 90}])

    def test_personal_has_one_beforesubmitprompt_inject_entry(self):
        self.assertEqual(ours(self.personal, "beforeSubmitPrompt"), [{"command": INJECT_COMMAND, "timeout": 45}])

    def test_the_adapter_is_on_no_other_event(self):
        others = [e for e, hooks in self.personal["hooks"].items() if e not in ("preToolUse", "beforeSubmitPrompt") and ours(self.personal, e)]
        self.assertEqual(others, [])

    def test_the_matcher_covers_the_tools_the_adapter_decides_and_no_more(self):
        for name in ("Shell", "Write", "Edit", "MCP:create_artifact", "MCP:update_artifact", "MCP:page", "CallDynamicTool"):
            self.assertRegex(name, MATCHER)
        for name in ("Read", "MCP:search_artifacts", "MCP:pages", "ShellX", "Task"):
            self.assertNotRegex(name, MATCHER)

    def test_the_other_guards_are_still_there(self):
        commands = [h["command"] for h in self.personal["hooks"]["preToolUse"]]
        self.assertTrue(any("shell_guard.py" in c for c in commands))
        self.assertTrue(any("browse_only_guard.py" in c for c in commands))
        self.assertTrue(any("cursor_agent_check.py" in h["command"] for h in self.personal["hooks"]["stop"]))

    def test_work_render_holds_no_trace_of_the_adapter(self):
        for word in ("comment_sync", "comment-sync", "shartifact", "beforeSubmitPrompt"):
            self.assertNotIn(word, self.work_text)

    def test_work_render_is_byte_identical_to_a_template_without_the_personal_adapter_blocks(self):
        cut = without_personal_comment_sync(self.tmpl)
        self.assertNotIn("comment_sync", cut)
        self.assertEqual(render(cut, "axon-work-computer"), self.work_text)

    def test_rendering_over_its_own_output_changes_nothing(self):
        again = render(self.tmpl, "personal", self.personal_text)
        self.assertEqual(json.loads(again), self.personal)
        self.assertEqual(len(ours(json.loads(again), "preToolUse")), 1)
        self.assertEqual(len(ours(json.loads(again), "beforeSubmitPrompt")), 1)

    def test_a_stale_adapter_entry_is_replaced_not_duplicated(self):
        stale = {"version": 1, "hooks": {"preToolUse": [{"command": 'python3 "$HOME/old/comment_sync_adapter.py" --harness cursor', "matcher": "Shell"}],
                                          "beforeSubmitPrompt": [{"command": 'python3 "$HOME/old/comment_sync_adapter.py" --event inject'}]}}
        got = json.loads(render(self.tmpl, "personal", json.dumps(stale)))
        self.assertEqual([h["command"] for h in ours(got, "preToolUse")], [GATE_COMMAND])
        self.assertEqual([h["command"] for h in ours(got, "beforeSubmitPrompt")], [INJECT_COMMAND])

    def test_foreign_entries_and_keys_survive_on_both_profiles(self):
        for profile in ("personal", "axon-work-computer"):
            got = json.loads(render(self.tmpl, profile, json.dumps(FOREIGN)))
            self.assertEqual(got["theme"], "keep-me")
            self.assertIn({"command": "/opt/team/lint.sh", "matcher": "Write"}, got["hooks"]["preToolUse"])
            self.assertIn({"command": "/opt/team/prompt-log.sh"}, got["hooks"]["beforeSubmitPrompt"])
            self.assertEqual(got["hooks"]["sessionStart"], [{"command": "/opt/team/start.sh"}])
            self.assertEqual(len(ours(got, "preToolUse")), 1 if profile == "personal" else 0)

    def test_foreign_entries_survive_a_second_personal_render(self):
        once = render(self.tmpl, "personal", json.dumps(FOREIGN))
        twice = json.loads(render(self.tmpl, "personal", once))
        self.assertEqual(twice, json.loads(once))
        self.assertIn({"command": "/opt/team/prompt-log.sh"}, twice["hooks"]["beforeSubmitPrompt"])

    def test_the_commands_run_the_deployed_adapter_through_sh(self):
        home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, home, True)
        hooks = home / ".local/share/agent-harness/hooks"
        hooks.mkdir(parents=True)
        shutil.copy(ADAPTER, hooks / "comment_sync_adapter.py")  # no gate scripts beside it: the adapter decides nothing
        env = dict(os.environ, HOME=str(home), AGENT_HARNESS_GUARD_LOG=os.devnull)
        payload = json.dumps({"hook_event_name": "preToolUse", "tool_name": "Shell", "tool_input": {"command": "ls", "cwd": "/tmp"}, "cwd": "/tmp"})
        gate = subprocess.run(["sh", "-c", GATE_COMMAND], input=payload, capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual((gate.returncode, gate.stdout), (1, ""), "cursor: no opinion is exit 1 with no output")
        inject = subprocess.run(["sh", "-c", INJECT_COMMAND], input=json.dumps({"cwd": "/tmp"}), capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual((inject.returncode, inject.stdout), (0, ""))


if __name__ == "__main__":
    unittest.main()
