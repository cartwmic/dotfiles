"""dot_claude/modify_settings.json.tmpl installs the pattern-kill guard (a PreToolUse hook on Bash, Monitor, Glob and Grep) on both desktop profiles,
replaces a stale copy of it, is idempotent, and leaves every other hook alone. Real chezmoi and jq, no real HOME."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402

os.environ.setdefault("AGENT_HARNESS_GUARD_LOG", os.devnull)  # the hook logs each refusal; a test run leaves no record in the real state dir

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import source_slice  # noqa: E402  (execute-template reads a slice of the source: only the templates its text reaches)
SETTINGS = ROOT / "dot_claude/modify_settings.json.tmpl"
COMMAND_LINUX = 'g="$HOME/.local/share/agent-harness/hooks/refuse_pattern_kill.py"; [ -r "$g" ] || exit 0; /usr/bin/python3 -I -B "$g"; [ $? -eq 2 ] && exit 2; exit 0'
COMMAND_DARWIN = 'g="$HOME/.local/share/agent-harness/hooks/refuse_pattern_kill.py"; [ -r "$g" ] || exit 0; python3 "$g"; [ $? -eq 2 ] && exit 2; exit 0'
COMMAND = COMMAND_DARWIN if sys.platform == "darwin" else COMMAND_LINUX
MARK = 'g="$HOME/.local/share/agent-harness/hooks/refuse_pattern_kill.py";'
USER_HOOK = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo user"}]}


def render(profile, chezmoi_os=None):
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "chezmoi.yaml"
        data = {"profile": profile, "hub": {"enabled": False}}
        cfg.write_text(json.dumps({"data": data}))
        cmd = ["chezmoi", "--source", str(source_slice.source_for(SETTINGS.read_text())), "--config", str(cfg), "--config-format", "yaml"]
        if chezmoi_os:
            cmd += ["--override-data", json.dumps({"chezmoi": {"os": chezmoi_os}})]
        cmd.append("execute-template")
        r = subprocess.run(cmd, input=SETTINGS.read_text(), capture_output=True, text=True, timeout=120, env=dict(os.environ, HOME=tmp))
    assert r.returncode == 0, r.stderr
    return r.stdout


def guards(settings):
    return [(g.get("matcher"), h["command"]) for g in settings.get("hooks", {}).get("PreToolUse", []) for h in g.get("hooks", []) if MARK in h.get("command", "")]


@unittest.skipUnless(shutil.which("chezmoi") and shutil.which("jq"), "chezmoi and jq needed")
class GuardSettingsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.scripts = {}
        for profile in ("personal", "axon-work-computer"):
            cls.scripts[profile] = cls.tmp / ("modify-" + profile)
            cls.scripts[profile].write_text(render(profile))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp)

    def modify(self, profile, settings):
        r = subprocess.run(["sh", str(self.scripts[profile])], input=json.dumps(settings), capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_both_profiles_get_exactly_one_guard_on_bash(self):
        for profile in self.scripts:
            with self.subTest(profile=profile):
                self.assertEqual(guards(self.modify(profile, {})), [("Bash|Monitor|Glob|Grep", COMMAND)])

    def test_linux_and_darwin_render_their_expected_interpreter_commands(self):
        for chezmoi_os, expected in (("linux", COMMAND_LINUX), ("darwin", COMMAND_DARWIN)):
            with self.subTest(chezmoi_os=chezmoi_os):
                script = render("axon-work-computer", chezmoi_os=chezmoi_os)
                r = subprocess.run(["sh", "-c", script], input="{}", capture_output=True, text=True, timeout=30)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(guards(json.loads(r.stdout)), [("Bash|Monitor|Glob|Grep", expected)])

    def test_the_guard_entry_refuses_when_its_limit_runs_out(self):
        """Without these two keys Claude Code waits ten minutes for a check that hangs and then runs the call. An old entry without them is replaced."""
        for profile in self.scripts:
            for start in ({}, {"hooks": {"PreToolUse": [{"matcher": "Bash|Monitor|Glob|Grep", "hooks": [{"type": "command", "command": COMMAND}]}]}}):
                with self.subTest(profile=profile, start=start):
                    ours = [h for g in self.modify(profile, start)["hooks"]["PreToolUse"] for h in g["hooks"] if h["command"] == COMMAND]
                    self.assertEqual(ours, [{"type": "command", "command": COMMAND, "timeout": 30, "onFailure": "block"}])

    def test_user_hooks_and_other_keys_are_kept_and_it_is_idempotent(self):
        for profile in self.scripts:
            with self.subTest(profile=profile):
                start = {"theme": "dark", "hooks": {"PreToolUse": [USER_HOOK], "Stop": [{"hooks": [{"type": "command", "command": "echo done"}]}]}}
                once = self.modify(profile, start)
                self.assertEqual(once["theme"], "dark")
                self.assertIn(USER_HOOK, once["hooks"]["PreToolUse"])
                self.assertEqual(
                    [g for g in once["hooks"]["Stop"] if "lead_turn_end.py" not in json.dumps(g) and "bin/agent-check" not in json.dumps(g) and (profile != "personal" or "bin/passages" not in json.dumps(g))],
                    start["hooks"]["Stop"],
                )   # these are owned by their own tests (passages is personal-only)
                self.assertEqual(guards(once), [("Bash|Monitor|Glob|Grep", COMMAND)])
                self.assertEqual(self.modify(profile, once), once)

    def test_a_stale_copy_is_replaced_not_duplicated(self):
        stale = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
            {"type": "command", "command": MARK + " [ -r \"$g\" ] || exit 0; python3 \"$g\""},
            {"type": "command", "command": "echo mentions agent-harness/hooks/refuse_pattern_kill.py but is the owner's"},
            {"type": "command", "command": "echo keep-me"}]}]}}
        for profile in self.scripts:
            with self.subTest(profile=profile):
                out = self.modify(profile, stale)
                self.assertEqual(guards(out), [("Bash|Monitor|Glob|Grep", COMMAND)])
                kept = [h["command"] for g in out["hooks"]["PreToolUse"] for h in g["hooks"]]
                self.assertIn("echo keep-me", kept)
                self.assertIn("echo mentions agent-harness/hooks/refuse_pattern_kill.py but is the owner's", kept)  # a mention is not ours

    def test_the_command_blocks_a_pattern_kill_and_never_blocks_when_the_script_is_missing(self):
        out = self.modify("personal", {})
        command = guards(out)[0][1]
        with tempfile.TemporaryDirectory() as home:
            def run(payload, home_dir):
                return subprocess.run(["sh", "-c", command], input=json.dumps(payload), capture_output=True, text=True, timeout=30,
                                      env=dict(os.environ, HOME=home_dir))
            pk = {"tool_name": "Bash", "tool_input": {"command": "pkill -f x"}}
            ok = {"tool_name": "Bash", "tool_input": {"command": "kill 123"}}
            self.assertEqual(run(pk, home).returncode, 0)  # script missing: allowed
            deployed = Path(home) / ".local/share/agent-harness/hooks"
            deployed.mkdir(parents=True)
            shutil.copy(ROOT / "dot_local/share/agent-harness/hooks/refuse_pattern_kill.py", deployed)
            blocked = run(pk, home)
            self.assertEqual(blocked.returncode, 2)
            self.assertIn("pkill is refused in agent sessions", blocked.stderr)
            self.assertEqual(run(ok, home).returncode, 0)


if __name__ == "__main__":
    unittest.main()
