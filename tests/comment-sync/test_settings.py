"""Artifact gate installation and comment hook retirement."""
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
import old_suite  # noqa: E402
import source_slice  # noqa: E402
MODIFY = ROOT / "dot_claude/modify_settings.json.tmpl"
IGNORE = ROOT / ".chezmoiignore"
HOOKS = ".local/share/agent-harness/hooks/"
PERSONAL_ONLY = (".local/bin/comment-sync", ".local/share/agent-harness/comment_sync.py",
                 ".local/bin/shartifact-publish", HOOKS + "shartifact_vouch_gate.py")
WORK_DATA = {"workGitHost": "git.example.test", "workGlmBaseUrl": "https://gateway.test", "workGlmKeyRef": "op://test/gateway",
             "workGlmModelId": "test-model", "workAwsProfile": "test-aws", "workDevportalMcpUrlRef": "op://test/devportal"}
USER_PRE = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo user pre"}]}
USER_PROMPT = {"hooks": [{"type": "command", "command": "echo user prompt"}]}


def ours(settings, event, marker):
    return [h["command"] for g in settings.get("hooks", {}).get(event, []) for h in g.get("hooks", []) if marker in h.get("command", "")]


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi not installed")
class Settings(unittest.TestCase):
    _rendered = {}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def render(self, template, profile, os_name="linux"):
        # Neither MODIFY nor IGNORE embeds homeDir/destDir (hook commands use literal $HOME), so (template, profile, os_name) uniquely keys the render.
        key = (str(template), profile, os_name)
        if not old_suite.OLD and key in Settings._rendered:
            return Settings._rendered[key]
        text = template.read_text()
        source = source_slice.source_for(text) if (not old_suite.OLD and source_slice.closure(text) is not None) else ROOT
        cfg = self.root / "chezmoi.yaml"
        cfg.write_text(json.dumps({"data": {"profile": profile, "hub": {"enabled": False}, **(WORK_DATA if profile == "axon-work-computer" else {})}}))
        done = subprocess.run(["chezmoi", "--source", str(source), "--config", str(cfg), "--config-format", "yaml", "execute-template", "--override-data", json.dumps({"chezmoi": {"os": os_name, "homeDir": str(self.root), "sourceDir": str(source), "destDir": str(self.root)}})],
                              input=text, capture_output=True, text=True, timeout=120, env=dict(os.environ, HOME=str(self.root)))
        self.assertEqual(done.returncode, 0, done.stderr)
        if not old_suite.OLD:
            Settings._rendered[key] = done.stdout
        return done.stdout

    def apply(self, profile, settings):
        script = self.root / ("modify-%s.sh" % profile)
        script.write_text(self.render(MODIFY, profile))
        done = subprocess.run(["sh", str(script)], input=json.dumps(settings), capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_upgrade_keeps_foreign_hooks_and_removes_retired_commands(self):
        old = lambda kind: {"hooks": [{"command": f"python3 hooks/comment_sync_{kind}.py"}]}
        first = self.apply("personal", {"hooks": {"PreToolUse": [USER_PRE, old("gate")], "UserPromptSubmit": [USER_PROMPT, old("inject")]}})
        self.assertNotIn("comment_sync", json.dumps(first))
        self.assertEqual(first["hooks"]["PreToolUse"][0], USER_PRE)
        self.assertEqual(first["hooks"]["UserPromptSubmit"], [USER_PROMPT])
        self.assertEqual(self.apply("personal", first), first)

    def test_personal_registers_the_vouch_gate_on_the_publish_tools_plane_pages_and_bash_write_edit_once(self):
        first = self.apply("personal", {"hooks": {"PreToolUse": [USER_PRE]}})
        groups = [g for g in first["hooks"]["PreToolUse"] if "shartifact_vouch_gate.py" in json.dumps(g)]
        self.assertEqual([g["matcher"] for g in groups], ["mcp__shartifacts__create_artifact|mcp__shartifacts__update_artifact|mcp__plane__page", "Bash|Write|Edit|NotebookEdit"])
        self.assertEqual(self.apply("personal", first), first)
        work = self.apply("axon-work-computer", first)
        self.assertNotIn("shartifact_vouch", json.dumps(work))

    def test_the_vouch_gate_command_refuses_a_publish_when_its_script_is_missing_and_passes_other_tools(self):
        mcp, bash = ours(self.apply("personal", {}), "PreToolUse", "shartifact_vouch_gate.py")
        env = dict(os.environ, HOME=str(self.root / "nohome"))
        run = lambda command: subprocess.run(["sh", "-c", command], env=env, capture_output=True, text=True, input="{}")
        self.assertEqual(run(mcp).returncode, 2)
        self.assertIn("is missing", run(mcp).stderr)
        self.assertEqual(run(bash).returncode, 0, "a missing script must not stop dotfiles-apply, the fix")
        self.assertIn("is missing", run(bash).stderr)
        for command, exit_code, expected in ((mcp, 0, 0), (mcp, 2, 2), (mcp, 1, 0), (bash, 2, 2), (bash, 1, 0)):
            home = self.root / ("vg%s%d" % (command is mcp, exit_code))
            hook = home / ".local/share/agent-harness/hooks/shartifact_vouch_gate.py"
            hook.parent.mkdir(parents=True, exist_ok=True)
            hook.write_text("import sys\nsys.exit(%d)\n" % exit_code)
            self.assertEqual(subprocess.run(["sh", "-c", command], env=dict(os.environ, HOME=str(home)), capture_output=True, input="{}", text=True).returncode, expected)

    def test_work_installs_neither_and_removes_them_from_a_file_that_has_them(self):
        installed = self.apply("personal", {"hooks": {"PreToolUse": [USER_PRE], "UserPromptSubmit": [USER_PROMPT]}})
        work = self.apply("axon-work-computer", installed)
        self.assertNotIn("comment_sync", json.dumps(work))
        self.assertEqual(work["hooks"]["PreToolUse"][0], USER_PRE)
        self.assertEqual(work["hooks"]["UserPromptSubmit"], [USER_PROMPT])
        fresh = self.apply("axon-work-computer", {})
        self.assertNotIn("comment_sync", json.dumps(fresh))
        self.assertNotIn("UserPromptSubmit", fresh.get("hooks", {}))

    def test_container_keeps_python_and_desktop_dispatches(self):
        template = ROOT / "dot_local/bin/executable_comment-sync.tmpl"
        for enabled, source in ((True, "dot_local/share/agent-harness/comment_sync.py"), (False, ".chezmoitemplates/comment-sync")):
            data = {"profile": "personal", "container": {"enabled": enabled}, "chezmoi": {"os": "linux"}}
            result = subprocess.run(["chezmoi", "--source", str(ROOT), "execute-template", "--override-data", json.dumps(data)],
                                    input=template.read_text(), text=True, capture_output=True, env=dict(os.environ, HOME=str(self.root)))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), (ROOT / source).read_text().strip())

    def test_the_registered_scripts_exist_and_only_the_personal_profile_deploys_them(self):
        for path in PERSONAL_ONLY:
            source = ROOT / path.replace(".local/bin/", "dot_local/bin/executable_").replace(".local/share/", "dot_local/share/")
            self.assertTrue(source.exists() or source.with_suffix(".tmpl").exists(), source)
            for profile, os_name in (("personal", "linux"), ("personal", "darwin"), ("axon-work-computer", "darwin"), ("axon-work-computer", "linux"), ("termux", "linux")):
                ignored = {line.strip() for line in self.render(IGNORE, profile, os_name).splitlines() if line.strip() and not line.startswith("#")}
                self.assertEqual(path in ignored, profile != "personal", (path, profile, os_name))


if __name__ == "__main__":
    unittest.main(verbosity=1)
