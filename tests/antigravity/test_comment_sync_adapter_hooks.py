"""The Antigravity hooks file registers the comment-sync and shartifacts vouch adapter on the personal profile only.

Real chezmoi renders dot_gemini/config/modify_hooks.json.tmpl and the script runs under sh. Personal holds the adapter as a third command of the run_command
PreToolUse group of agent-harness-shell-guard (`comment_sync_adapter.py --harness antigravity`; agy has no MCP hook and no context injection, so there is no inject entry);
the work profile holds nothing of it, and its render does not depend on the personal-only blocks of the template. The exact command runs through `sh -c` in a scratch HOME.

    python3 tests/antigravity/test_comment_sync_adapter_hooks.py -v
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

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agy_apply import HARNESS, HOOKS_TMPL, access  # noqa: E402

ADAPTER = HARNESS / "hooks/executable_comment_sync_adapter.py"
COMMAND = 'python3 -I "$HOME/.local/share/agent-harness/hooks/comment_sync_adapter.py" --harness antigravity'
NAME = "agent-harness-shell-guard"
FOREIGN = {
    "team-lint": {"enabled": True, "PreToolUse": [{"matcher": "run_command", "hooks": [{"type": "command", "command": "/opt/team/lint.sh", "timeout": 5}]}]},
    "other": {"enabled": False},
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


def commands(doc):
    return [h["command"] for group in doc[NAME]["PreToolUse"] for h in group["hooks"]]


def adapter_commands(doc):
    return [c for name, hook in doc.items() for group in hook.get("PreToolUse", []) for h in group.get("hooks", []) if "comment_sync_adapter.py" in h["command"] for c in [h["command"]]]


@unittest.skipUnless(shutil.which("chezmoi") and shutil.which("jq"), "chezmoi and jq needed")
class AntigravityCommentSyncHooks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpl = HOOKS_TMPL.read_text()
        cls.personal_text = render(cls.tmpl, "personal")
        cls.personal = json.loads(cls.personal_text)
        cls.work_text = render(cls.tmpl, "axon-work-computer")

    def test_personal_runs_the_adapter_on_run_command_with_the_exact_command(self):
        groups = self.personal[NAME]["PreToolUse"]
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["matcher"], "run_command")
        self.assertEqual([h for h in groups[0]["hooks"] if "comment_sync_adapter.py" in h["command"]], [{"type": "command", "command": COMMAND, "timeout": 90}])
        self.assertEqual(adapter_commands(self.personal), [COMMAND])

    def test_the_adapter_comes_after_the_shell_and_browse_only_guards(self):
        got = commands(self.personal)
        self.assertEqual(len(got), 3)
        self.assertIn("antigravity_guard.py", got[0])
        self.assertIn("browse_only_antigravity.py", got[1])
        self.assertEqual(got[2], COMMAND)

    def test_there_is_no_inject_entry_and_no_other_event(self):
        self.assertNotIn("--event", COMMAND)
        for name, hook in self.personal.items():
            for event in hook:
                if event not in ("enabled", "PreToolUse", "Stop"):
                    self.fail("unexpected event %s in %s" % (event, name))
        self.assertEqual([c for c in json.dumps(self.personal["agent-check-stop"]).split('"') if "comment_sync" in c], [])

    def test_work_render_holds_no_trace_of_the_adapter(self):
        for word in ("comment_sync", "comment-sync", "shartifact", "comment_sync_adapter"):
            self.assertNotIn(word, self.work_text)
        self.assertEqual(len(commands(json.loads(self.work_text))), 2)

    def test_work_render_is_byte_identical_to_a_template_without_the_personal_adapter_blocks(self):
        cut = without_personal_comment_sync(self.tmpl)
        self.assertNotIn("comment_sync", cut)
        self.assertEqual(render(cut, "axon-work-computer"), self.work_text)

    def test_rendering_over_its_own_output_changes_nothing(self):
        again = json.loads(render(self.tmpl, "personal", self.personal_text))
        self.assertEqual(again, self.personal)
        self.assertEqual(adapter_commands(again), [COMMAND])

    def test_a_stale_adapter_command_is_replaced_not_duplicated(self):
        stale = {NAME: {"enabled": True, "PreToolUse": [{"matcher": "run_command", "hooks": [{"type": "command", "command": 'python3 "$HOME/old/comment_sync_adapter.py"', "timeout": 1}]}]}}
        got = json.loads(render(self.tmpl, "personal", json.dumps(stale)))
        self.assertEqual(adapter_commands(got), [COMMAND])

    def test_foreign_named_hooks_survive_on_both_profiles_and_a_second_render(self):
        for profile in ("personal", "axon-work-computer"):
            once = render(self.tmpl, profile, json.dumps(FOREIGN))
            got = json.loads(once)
            self.assertEqual(got["team-lint"], FOREIGN["team-lint"])
            self.assertEqual(got["other"], FOREIGN["other"])
            self.assertEqual(len(adapter_commands(got)), 1 if profile == "personal" else 0)
            self.assertEqual(json.loads(render(self.tmpl, profile, once)), got)

    def test_the_command_runs_the_deployed_adapter_through_sh(self):
        home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, home, True)
        hooks = home / ".local/share/agent-harness/hooks"
        hooks.mkdir(parents=True)
        shutil.copy(ADAPTER, hooks / "comment_sync_adapter.py")  # no gate scripts beside it: the adapter decides nothing
        env = dict(os.environ, HOME=str(home), AGENT_HARNESS_GUARD_LOG=os.devnull)
        payload = json.dumps({"hookEventName": "PreToolUse", "toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}, "cwd": "/tmp"})
        done = subprocess.run(["sh", "-c", COMMAND], input=payload, capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), {"decision": "allow"})


if __name__ == "__main__":
    unittest.main()
