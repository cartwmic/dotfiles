"""dot_cursor/modify_hooks.json.tmpl installs the coordinator's Cursor T3 hooks on the work profile
from `src/t3-hook/hook.ts --print-cursor-hooks-json`, keeping unrelated hooks and older checkouts intact, removes them on every
personal machine (whatever its local data says), and installs one Shell guard entry (tests/cursor/test_shell_guard.py runs that entry) whatever the coordinator checkout is.

    python3 -m unittest discover -s tests/t3-hook -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/support"))
import source_slice  # noqa: E402  (a render reads a slice of the source: only the templates its text reaches)
HOOKS_TMPL = ROOT / "dot_cursor/modify_hooks.json.tmpl"
WORK, PERSONAL = "axon-work-computer", "personal"
STATE = "$HOME/.local/share/coordinator-work"
SCRATCH = Path(tempfile.mkdtemp())


def printing_hook(payload):
    return ("if (process.argv.includes('--print-cursor-hooks-json')) {\n"
            "  process.stdout.write(%s);\n  process.exit(0);\n}\n" % json.dumps(json.dumps(payload)))


OLDER_SRC = "process.exit(1);\n"
GUARD = {"command": ('python3 -I' if sys.platform == "darwin" else '/usr/bin/python3 -I -B') + ' "$HOME/.cursor/hooks/shell_guard.py"', "matcher": "Shell"}
# The personal profile also gets the agent-check relay (afterAgentResponse saves the reply, stop checks it); the work profile gets neither entry.
RELAY_EDIT = {"command": 'python3 -I "$HOME/.local/share/agent-harness/hooks/cursor_agent_check.py" after-edit', "timeout": 10}
RELAY_TOOL = {"command": 'python3 -I "$HOME/.local/share/agent-harness/hooks/cursor_agent_check.py" post-tool', "matcher": "^(Shell|MCP:(workitem|t3_thread_launch)|CallDynamicTool)$", "timeout": 10}
RELAY_CHILD = {"command": 'python3 -I "$HOME/.local/share/agent-harness/hooks/cursor_agent_check.py" child-stop', "timeout": 10}
RELAY_AFTER = {"command": 'python3 -I "$HOME/.local/share/agent-harness/hooks/cursor_agent_check.py" after-response', "timeout": 10}
RELAY_STOP = {"command": 'python3 -I "$HOME/.local/share/agent-harness/hooks/cursor_agent_check.py" stop', "timeout": 30}

# The personal profile also gets the vouch and shartifacts-vouch adapter (tests/cursor/test_vouch_adapter_hooks.py covers it): a preToolUse entry.
VOUCH_PRE = {"command": '/usr/bin/python3 -I -B "$HOME/.local/share/agent-harness/hooks/vouch_adapter.py" --harness cursor', "matcher": "^(Shell|Write|Edit|MCP:(create_artifact|update_artifact|page)|CallDynamicTool)$", "timeout": 90}


def without_t3_text(doc):
    """The hooks without the check of public text in T3's own tools, which the personal profile also gets (tests/t3-text-gate covers it)."""
    pre = doc["hooks"]["preToolUse"]
    doc["hooks"]["preToolUse"] = [h for h in pre if "t3_text_gate.py" not in h["command"]]
    return doc


PRINTED = {
    "schema": 1,
    "rulesPages": 3,
    "reseatPages": 3,
    "entries": [
        {"event": "preToolUse", "matcher": "^(MCP:(t3_thread_send)|CallDynamicTool)$", "args": ["--cursor"], "failClosed": True, "target": "hook"},
        {"event": "sessionStart", "args": ["--cursor"], "failClosed": True, "target": "hook"},
        {"event": "sessionStart", "args": ["--cursor"], "failClosed": False, "target": "coordinator"},
        {"event": "beforeSubmitPrompt", "args": ["--cursor"], "failClosed": True, "target": "coordinator"},
        {"event": "stop", "args": ["--cursor"], "failClosed": False, "target": "coordinator"},
    ],
}


def checkout(name, src):
    repo = SCRATCH / name
    (repo / "src/t3-hook").mkdir(parents=True)
    (repo / "src/t3-hook/hook.ts").write_text(src)
    return str(repo)


NEW = checkout("new", printing_hook(PRINTED))
OLDER = checkout("older", OLDER_SRC)
MISSING = str(SCRATCH / "missing")


def render(data):
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "chezmoi.yaml"
        cfg.write_text(json.dumps({"data": dict(data, hub={"enabled": False})}))
        r = subprocess.run(
            ["chezmoi", "--source", str(source_slice.source_for(HOOKS_TMPL.read_text())), "--config", str(cfg), "--config-format", "yaml", "execute-template"],
            input=HOOKS_TMPL.read_text(),
            capture_output=True,
            text=True,
            timeout=120,
            env=dict(os.environ, HOME=tmp),
        )
    assert r.returncode == 0, r.stderr
    return r.stdout


def tearDownModule():
    shutil.rmtree(SCRATCH, ignore_errors=True)


@unittest.skipUnless(shutil.which("chezmoi") and shutil.which("jq"), "chezmoi and jq needed")
class CursorHooksModifyTest(unittest.TestCase):
    def test_installs_printed_cursor_hooks_on_the_work_profile_only_and_preserves_user_hooks(self):
        user = {"version": 1, "hooks": {"beforeSubmitPrompt": [{"command": "echo user"}], "preToolUse": [{"command": "node /old/src/t3-hook/hook.ts"}]}}
        for profile in (PERSONAL, WORK):
            script = render({"profile": profile, "instances": {"coordinator": {"repo": NEW}}})
            r = subprocess.run(["sh", "-c", script], input=json.dumps(user), capture_output=True, text=True, timeout=30)
            self.assertEqual((r.returncode, r.stderr), (0, ""), profile)
            out = json.loads(r.stdout)
            self.assertEqual(out["version"], 1)
            self.assertEqual(out["hooks"]["beforeSubmitPrompt"][0], {"command": "echo user"})
            cmds = [h["command"] for arr in out["hooks"].values() for h in arr]
            self.assertFalse(any("/old/" in c for c in cmds))
            for script_path in ("src/t3-hook/hook.ts", "src/t3-coordinator/hook.ts"):
                self.assertEqual(any(script_path in c and STATE in c for c in cmds), profile == WORK, profile)
                self.assertEqual(any(script_path in c for c in cmds), profile == WORK, profile)
            if profile == WORK:  # byte for byte: nothing in front of node but the state folder (no cache variable, so a call writes nothing under HOME)
                self.assertIn('COORDINATOR_STATE_DIR="%s" node --experimental-strip-types --disable-warning=ExperimentalWarning \'%s/src/t3-hook/hook.ts\' --cursor' % (STATE, NEW),
                              [c.removesuffix(" || exit 2") for c in cmds])
            # Idempotent on second apply
            r2 = subprocess.run(["sh", "-c", script], input=r.stdout, capture_output=True, text=True, timeout=30)
            self.assertEqual(r2.stdout, r.stdout)

    def test_older_checkout_keeps_existing_and_warns_once(self):
        existing = {"version": 1, "hooks": {"sessionStart": [{"command": "echo keep"}]}}
        script = render({"profile": WORK, "instances": {"coordinator": {"repo": OLDER}}})
        r = subprocess.run(["sh", "-c", script], input=json.dumps(existing), capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0)
        self.assertIn("WARN", r.stderr)
        self.assertEqual(json.loads(r.stdout), {"version": 1, "hooks": {"sessionStart": [{"command": "echo keep"}], "preToolUse": [GUARD]}})

    def test_missing_or_removed_cleans_only_ours(self):
        existing = {"version": 1, "hooks": {"beforeSubmitPrompt": [{"command": "echo user"}, {"command": "node /x/src/t3-coordinator/hook.ts --cursor"}]}}
        script = render({"profile": PERSONAL, "instances": {"coordinator": {"repo": MISSING}}})
        r = subprocess.run(["sh", "-c", script], input=json.dumps(existing), capture_output=True, text=True, timeout=30)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertEqual(
            without_t3_text(json.loads(r.stdout)),
            {"version": 1, "hooks": {"beforeSubmitPrompt": [{"command": "echo user"}], "preToolUse": [GUARD, VOUCH_PRE], "postToolUse": [RELAY_TOOL], "subagentStop": [RELAY_CHILD], "afterFileEdit": [RELAY_EDIT], "afterAgentResponse": [RELAY_AFTER], "stop": [RELAY_STOP]}},
        )

    def test_one_shell_guard_entry_beside_the_t3_entries_and_a_foreign_one_on_every_checkout(self):
        foreign = {"command": "echo mine", "matcher": "Read"}
        stale_guard = {"command": "python3 /old/.cursor/hooks/shell_guard.py", "matcher": "Shell"}  # an older spelling of ours: replaced, not duplicated
        user = {"version": 1, "hooks": {"preToolUse": [foreign, stale_guard]}}
        for profile in (PERSONAL, WORK):
            for name, repo in (("new", NEW), ("older", OLDER), ("missing", MISSING)):
                with self.subTest(profile=profile, checkout=name):
                    script = render({"profile": profile, "instances": {"coordinator": {"repo": repo}}})
                    r = subprocess.run(["sh", "-c", script], input=json.dumps(user), capture_output=True, text=True, timeout=30)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    pre = json.loads(r.stdout)["hooks"]["preToolUse"]
                    self.assertEqual([h for h in pre if "shell_guard.py" in h["command"]], [GUARD])
                    self.assertIn(foreign, pre)
                    self.assertEqual(any("src/t3-hook/hook.ts" in h["command"] for h in pre), profile == WORK and name == "new")  # the T3 entries stay as they were on work, and are on no personal machine
                    r2 = subprocess.run(["sh", "-c", script], input=r.stdout, capture_output=True, text=True, timeout=30)
                    self.assertEqual(r2.stdout, r.stdout)

    def test_the_agent_check_relay_is_personal_only_added_once_and_keeps_foreign_stop_hooks(self):
        foreign = {"command": "echo mine"}
        stale_relay = {"command": "python3 /old/hooks/cursor_agent_check.py stop"}  # an older spelling of ours: replaced, not duplicated
        user = {"version": 1, "hooks": {"stop": [foreign, stale_relay], "afterAgentResponse": [foreign]}}
        for name, repo in (("new", NEW), ("missing", MISSING)):
            personal = render({"profile": PERSONAL, "instances": {"coordinator": {"repo": repo}}})
            work = render({"profile": WORK, "instances": {"coordinator": {"repo": repo}}})
            with self.subTest(checkout=name):
                # The work script has no trace of the relay: the gate is in the template, not in the jq program.
                for word in ("cursor_agent_check", "agent-check", "afterAgentResponse"):
                    self.assertNotIn(word, work)
                r = subprocess.run(["sh", "-c", personal], input=json.dumps(user), capture_output=True, text=True, timeout=30)
                self.assertEqual((r.returncode, r.stderr), (0, ""))
                hooks = json.loads(r.stdout)["hooks"]
                self.assertEqual([h for h in hooks["stop"] if "cursor_agent_check" in h["command"]], [RELAY_STOP])
                self.assertEqual(hooks["postToolUse"], [RELAY_TOOL])
                self.assertEqual(hooks["subagentStop"], [RELAY_CHILD])
                self.assertEqual(hooks["afterFileEdit"], [RELAY_EDIT])
                self.assertEqual(hooks["afterAgentResponse"], [foreign, RELAY_AFTER])
                self.assertIn(foreign, hooks["stop"])
                self.assertFalse(any("src/t3-coordinator/hook.ts" in h["command"] for h in hooks["stop"]))
                r2 = subprocess.run(["sh", "-c", personal], input=r.stdout, capture_output=True, text=True, timeout=30)
                self.assertEqual(r2.stdout, r.stdout)
                # The work render leaves a relay entry another profile wrote alone only if it is not ours; it never adds one.
                w = subprocess.run(["sh", "-c", work], input=json.dumps(user), capture_output=True, text=True, timeout=30)
                self.assertEqual((w.returncode, w.stderr), (0, ""))
                self.assertNotIn(RELAY_STOP, json.loads(w.stdout)["hooks"]["stop"])
                self.assertEqual(any("src/t3-coordinator/hook.ts" in h["command"] for h in json.loads(w.stdout)["hooks"]["stop"]), name == "new")  # the T3 stop entry stays
                self.assertNotIn(RELAY_EDIT, json.loads(w.stdout)["hooks"].get("afterFileEdit", []))
                self.assertNotIn(RELAY_AFTER, json.loads(w.stdout)["hooks"].get("afterAgentResponse", []))


if __name__ == "__main__":
    unittest.main()
