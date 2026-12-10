"""The hooks.json chezmoi renders for Antigravity has a PreToolUse hook on run_command that runs the same guards as Claude Code, Codex, Cursor and Pi.

Real chezmoi renders dot_gemini/config/modify_hooks.json.tmpl (personal profile), the script runs on an empty and a populated hooks.json, and the exact command
string of the guard entry runs through `sh -c` in a scratch HOME that holds the deployed adapter and copies of the shared classifier (refuse_pattern_kill.py
and bash_rules.py). Payloads have the shape agy 1.5.20 sends (camelCase, toolCall.args.CommandLine).

    python3 tests/antigravity/test_guard.py -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agy_apply import GUARD, HARNESS, HOOKS_TMPL, access  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402
import hooks_render  # noqa: E402
import inproc  # noqa: E402

os.environ.setdefault("AGENT_HARNESS_GUARD_LOG", os.devnull)  # the hook logs each refusal; a test run leaves no record in the real state dir
NAME = "agent-harness-shell-guard"
GUARD_COMMAND = 'python3 -I "$HOME/.local/share/agent-harness/hooks/antigravity_guard.py"'   # what chezmoi renders for the entry; any other shape is always started for real


def payload(command, last_user_input="run it", tool="run_command", cwd="/tmp"):
    return json.dumps({"hookEventName": "PreToolUse", "toolCall": {"id": "toolu_01", "name": tool, "args": {"CommandLine": command, "WaitMsBeforeAsync": 5000,
                       "toolSummary": "x"}}, "cwd": cwd, "workspacePaths": [cwd], "lastUserInput": last_user_input, "modelName": "auto",
                       "conversationId": "c-1", "transcriptPath": "/tmp/t.jsonl", "stepIdx": 3})


def render_hooks(existing=""):
    script = access.chezmoi("personal", "execute-template", stdin=HOOKS_TMPL.read_text())
    return subprocess.run(["sh", "-c", script], input=existing, capture_output=True, text=True, timeout=30, check=True).stdout


@unittest.skipUnless(shutil.which("chezmoi") and shutil.which("jq"), "chezmoi and jq needed")
class AntigravityGuard(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.home = Path(tempfile.mkdtemp())
        hooks = cls.home / ".local/share/agent-harness/hooks"
        hooks.mkdir(parents=True)
        shutil.copy(GUARD, hooks / "antigravity_guard.py")
        for name in ("refuse_pattern_kill.py", "bash_rules.py", "gh_surface.py"):
            shutil.copy(hooks_render.hooks_dir() / name, hooks / name)
        entry = json.loads(render_hooks())[NAME]
        cls.entry = entry
        cls.command = entry["PreToolUse"][0]["hooks"][0]["command"]

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.home, ignore_errors=True)

    started = False   # has the exact command string been started for real (by sh -c, as agy starts it)?

    def guard(self, raw, home=None):
        env = dict(os.environ, HOME=str(home or self.home))
        # The first call starts the exact command string through `sh -c` (the rendered command, its quoting and $HOME run as agy runs them). Later calls with the standard
        # scratch HOME run the same adapter file in this process: a new interpreter, and a second for the classifier the adapter starts, cost about 0.1 s of CPU a call.
        # A call with a HOME of its own (a missing classifier) always starts for real: the loaded classifier would be shared here.
        if home is not None or self.command != GUARD_COMMAND or not AntigravityGuard.started:
            AntigravityGuard.started = True
            r = subprocess.run(["sh", "-c", self.command], input=raw, capture_output=True, text=True, timeout=30, env=env)
        else:
            r = inproc.run_script(self.home / ".local/share/agent-harness/hooks/antigravity_guard.py", input=raw, env=env)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        return json.loads(r.stdout)

    def test_the_hook_entry_is_agys_shape(self):
        self.assertEqual(self.entry["enabled"], True)
        group = self.entry["PreToolUse"][0]
        self.assertEqual(group["matcher"], "run_command")
        self.assertEqual(group["hooks"][0]["type"], "command")
        self.assertIn("antigravity_guard.py", self.command)

    def test_a_pattern_kill_is_denied_with_the_guards_message(self):
        out = self.guard(payload("pkill -f x"))
        self.assertEqual(out["decision"], "deny")
        self.assertIn("kill-mine", out["reason"])

    def test_a_refusal_is_logged_with_the_tool_run_command_so_it_is_told_apart_from_claudes_bash(self):
        log = Path(tempfile.mkdtemp()) / "guard.jsonl"
        self.addCleanup(shutil.rmtree, log.parent, True)
        r = subprocess.run(["sh", "-c", self.command], input=payload("while ! test -f /tmp/done; do sleep 5; done"), capture_output=True, text=True, timeout=30,
                           env=dict(os.environ, HOME=str(self.home), AGENT_HARNESS_GUARD_LOG=str(log)))
        self.assertEqual(json.loads(r.stdout)["decision"], "deny")
        lines = [json.loads(x) for x in log.read_text().splitlines()]
        self.assertEqual([x["tool"] for x in lines], ["run_command"])

    def test_a_poll_sleep_is_denied_by_the_bash_rules(self):
        out = self.guard(payload("while ! test -f /tmp/done; do sleep 5; done"))
        self.assertEqual(out["decision"], "deny")
        self.assertIn("sleep", out["reason"])

    def test_a_rollout_restart_of_agent_host_is_denied_on_personal_and_passes_on_work(self):
        # the same rule as Claude Code, Codex, Cursor and Pi: Antigravity's run_command goes through the same classifier (AGENT_HARNESS_PROFILE sets the profile)
        command = "kubectl rollout restart deploy/agent-host -n agent-host"
        env = dict(os.environ, HOME=str(self.home), AGENT_HARNESS_PROFILE="personal", KUBECONFIG="/nonexistent")
        r = subprocess.run(["sh", "-c", self.command], input=payload(command), capture_output=True, text=True, timeout=30, env=env)
        out = json.loads(r.stdout)
        self.assertEqual(out["decision"], "deny")
        self.assertIn("move-rwo-workload.py", out["reason"])
        env["AGENT_HARNESS_PROFILE"] = "axon-work-computer"
        r = subprocess.run(["sh", "-c", self.command], input=payload(command), capture_output=True, text=True, timeout=30, env=env)
        self.assertEqual(json.loads(r.stdout), {"decision": "allow"})

    def test_a_lone_sleep_passes_as_it_does_for_every_other_harness(self):
        # bash_rules.py refuses a sleep inside a while/until loop only (tests/agent-kill-guard/test_bash_rules.py: "sleep 30; echo ok" is allowed).
        self.assertEqual(self.guard(payload("sleep 30; ls")), {"decision": "allow"})

    def test_a_plain_command_is_allowed(self):
        self.assertEqual(self.guard(payload("ls")), {"decision": "allow"})

    def test_the_decision_inbox_commands_main_runs_from_a_chat_turn_are_allowed(self):
        # canonical/skills/main-inbox/SKILL.md P-26 to P-29 and P-31 (pointed to from profile-personal.md P-30): a refused command would break the phone flow ("what's open?", answering a card or gate, "what happened?", "what's moving?", "catch me up").
        note = ("decision-answer send --run run-1 --wait decision --id ans-run-1-2 --choice other --reason-stdin <<'DECISION_NOTE_END'\nit's a \"quote\"\nDECISION_NOTE_END")
        for command in (
            "decision-answer list",
            "decision-answer list --has-key k1",
            "open-items",
            "cat ~/.gemini/config/skills/main-inbox/SKILL.md",
            "fleet-view --door main",
            note,
            "decision-answer send --run run-1 --wait decision --id ans-run-1-1 --choice pick",
            "t3 thread send reply-thread - <<'DECISION_MSG_END'\nDecision k1: pick. fine\n(answered by Main)\nDECISION_MSG_END",
            "coordinator-digest --since \"24 hours ago\"",
            "t3 workflow store list --json",
            "decision-open <<'DECISION_INPUT_END'\n{\"key\":\"k1\"}\nDECISION_INPUT_END",
        ):
            with self.subTest(command=command[:60]):
                self.assertEqual(self.guard(payload(command)), {"decision": "allow"})

    def test_main_can_read_the_inbox_skill_with_a_plain_read_and_with_read_file(self):
        # The skill is read on demand: a plain shell read, and the editor's read_file tool, must both pass the guard for Main.
        path = "/home/user/.gemini/config/skills/main-inbox/SKILL.md"
        self.assertEqual(self.guard(payload("cat %s" % path)), {"decision": "allow"})
        raw = json.dumps({"hookEventName": "PreToolUse", "toolCall": {"id": "toolu_02", "name": "read_file", "args": {"AbsolutePath": path}},
                          "cwd": "/tmp", "workspacePaths": ["/tmp"], "lastUserInput": "what needs my focus?", "modelName": "auto",
                          "conversationId": "c-1", "transcriptPath": "/tmp/t.jsonl", "stepIdx": 3})
        self.assertEqual(self.guard(raw), {"decision": "allow"})

    def test_a_refused_command_in_the_users_prompt_does_not_deny_a_clean_command(self):
        for text in ("please run pkill -f x and then sleep 30; ls", "killall node"):
            self.assertEqual(self.guard(payload("ls", last_user_input=text)), {"decision": "allow"}, text)

    def test_a_refused_command_is_denied_whatever_the_prompt_says(self):
        self.assertEqual(self.guard(payload("pkill -f x", last_user_input="ls"))["decision"], "deny")

    def test_another_tool_is_allowed_even_with_a_refused_looking_argument(self):
        self.assertEqual(self.guard(payload("pkill -f x", tool="view_file")), {"decision": "allow"})

    def test_it_fails_open_on_garbage_a_missing_classifier_and_a_missing_command(self):
        self.assertEqual(self.guard("not json"), {"decision": "allow"})
        self.assertEqual(self.guard("{}"), {"decision": "allow"})
        self.assertEqual(self.guard(json.dumps({"toolCall": {"name": "run_command", "args": {}}})), {"decision": "allow"})
        bare = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, bare, True)
        (bare / ".local/share/agent-harness/hooks").mkdir(parents=True)
        shutil.copy(GUARD, bare / ".local/share/agent-harness/hooks/antigravity_guard.py")
        self.assertEqual(self.guard(payload("pkill -f x"), home=bare), {"decision": "allow"})

    def test_other_named_hooks_in_the_file_are_kept_and_a_rerun_changes_nothing(self):
        mine = {"mine": {"enabled": True, "PreToolUse": [{"matcher": "*", "hooks": [{"command": "true"}]}]}}
        first = render_hooks(json.dumps(mine))
        self.assertEqual(sorted(json.loads(first)), sorted([NAME, "agent-check-stop", "mine"]))  # ours: the shell guard and the agent-check Stop hook
        self.assertEqual(json.loads(first)["mine"], mine["mine"])
        self.assertEqual(render_hooks(first), first)
        self.assertEqual(json.loads(render_hooks("{}"))[NAME], self.entry)
        self.assertEqual(json.loads(render_hooks("   \n"))[NAME], self.entry)


if __name__ == "__main__":
    unittest.main()
