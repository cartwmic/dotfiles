"""dot_claude/modify_settings.json.tmpl wires the browse-only guard (a PreToolUse hook on Bash, Monitor, the file-editing
tools, Read and every mcp__ tool) into ~/.claude/settings.json on both desktop profiles, replaces a stale copy of it, and
is idempotent. The rendered hook command itself is run against the shared cases file with a scratch HOME and
XDG_STATE_HOME: refuse exits 2, allow exits 0. Real chezmoi and jq, no real HOME, no browser.

tests/browse-only/cases.json (owned by the core step) is a JSON list of cases
    {"name": str, "tool_name": str, "tool_input": {...}, "expect": "refuse" | "allow"}
Every adapter module in this directory runs the same file.

Hook-path substitution, documented: the rendered command runs
    python3 -I "$HOME/.local/share/agent-harness/hooks/browse_only_hook.py" --harness claude
with $HOME expanded when the hook runs. The test points HOME at a scratch dir and copies the clone's hook scripts into
<scratch>/.local/share/agent-harness/hooks/ - exactly where chezmoi deploys dot_local/share/agent-harness/hooks/* - so the
command runs the clone's hook under the rendered wiring. XDG_STATE_HOME points at a second scratch dir, so the refusal
log lands outside the real home.
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SETTINGS = ROOT / "dot_claude/modify_settings.json.tmpl"
CASES = ROOT / "tests/browse-only/cases.json"
HOOK = ROOT / "dot_local/share/agent-harness/hooks/browse_only_hook.py"
HOOK_CORE = ROOT / "dot_local/share/agent-harness/hooks/browse_only.py"
MARKER = 'g="$HOME/.local/share/agent-harness/hooks/browse_only_hook.py";'
MATCHER = "Bash|Monitor|Write|Edit|MultiEdit|NotebookEdit|Read|mcp__.*"
MATCHED = ["Bash", "Monitor", "Write", "Edit", "MultiEdit", "NotebookEdit", "Read",
           "mcp__t3-code__preview_open", "mcp__rea__inspect_web_page"]
UNMATCHED = ["Glob"]


def render(profile):
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "chezmoi.yaml"
        cfg.write_text(json.dumps({"data": {"profile": profile, "hub": {"enabled": False}}}))
        r = subprocess.run(["chezmoi", "--source", str(ROOT), "--config", str(cfg), "--config-format", "yaml", "execute-template"],
                           input=SETTINGS.read_text(), capture_output=True, text=True, timeout=120, env=dict(os.environ, HOME=tmp))
    assert r.returncode == 0, r.stderr
    return r.stdout


def browse_guards(settings):
    return [(g.get("matcher"), h["command"]) for g in settings.get("hooks", {}).get("PreToolUse", []) for h in g.get("hooks", []) if h.get("command", "").startswith(MARKER)]


@unittest.skipUnless(shutil.which("chezmoi") and shutil.which("jq"), "chezmoi and jq needed")
class ClaudeAdapterCases(unittest.TestCase):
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

    def run_hook(self, profile, payload):
        """Run the rendered browse-only hook command with HOME and XDG_STATE_HOME in a scratch dir and the clone's
        hook scripts deployed where chezmoi would deploy them (see module docstring)."""
        home = self.tmp / ("home-" + profile)
        state = self.tmp / ("state-" + profile)
        deployed = home / ".local/share/agent-harness/hooks"
        deployed.mkdir(parents=True, exist_ok=True)
        for src in (HOOK, HOOK_CORE):
            shutil.copy(src, deployed / src.name)
        command = browse_guards(self.modify(profile, {}))[0][1]
        return subprocess.run(["sh", "-c", command], input=json.dumps(payload), capture_output=True, text=True, timeout=30,
                              env=dict(os.environ, HOME=str(home), XDG_STATE_HOME=str(state)))

    def test_both_profiles_get_exactly_one_browse_guard_with_the_right_matcher(self):
        for profile in self.scripts:
            with self.subTest(profile=profile):
                self.assertEqual(browse_guards(self.modify(profile, {})), [(MATCHER, browse_guards(self.modify(profile, {}))[0][1])])
                self.assertIn("browse_only_hook.py", browse_guards(self.modify(profile, {}))[0][1])
                self.assertIn("--harness claude", browse_guards(self.modify(profile, {}))[0][1])

    def test_the_matcher_matches_each_covered_tool_name_and_not_glob(self):
        # Claude Code applies the matcher as a regex matched against the whole tool name.
        for profile in self.scripts:
            matcher = browse_guards(self.modify(profile, {}))[0][0]
            with self.subTest(profile=profile):
                for name in MATCHED:
                    self.assertIsNotNone(re.fullmatch(matcher, name), name)
                for name in UNMATCHED:
                    self.assertIsNone(re.fullmatch(matcher, name), name)

    def test_user_hooks_are_kept_and_it_is_idempotent_and_a_stale_copy_is_replaced(self):
        user = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo user"}]}
        stale = {"hooks": {"PreToolUse": [
            {"matcher": "Bash|Monitor", "hooks": [{"type": "command", "command": MARKER + " [ -r \"$g\" ] || exit 0; python3 \"$g\""}]},
            {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo mentions browse_only_hook.py but is the owner's"},
                                          {"type": "command", "command": "echo keep-me"}]}]}}
        for profile in self.scripts:
            with self.subTest(profile=profile):
                start = {"theme": "dark", "hooks": {"PreToolUse": [user]}}
                once = self.modify(profile, start)
                self.assertEqual(once["theme"], "dark")
                self.assertIn(user, once["hooks"]["PreToolUse"])
                self.assertEqual(len(browse_guards(once)), 1)
                self.assertEqual(self.modify(profile, once), once)
                twice = self.modify(profile, self.modify(profile, stale))
                self.assertEqual(len(browse_guards(twice)), 1)
                kept = [h["command"] for g in twice["hooks"]["PreToolUse"] for h in g["hooks"]]
                self.assertIn("echo keep-me", kept)
                self.assertIn("echo mentions browse_only_hook.py but is the owner's", kept)  # a mention is not ours

    @unittest.skipUnless(HOOK.is_file() and HOOK_CORE.is_file(), "browse_only_hook.py / browse_only.py not in the tree yet (core step)")
    @unittest.skipUnless(CASES.is_file(), "tests/browse-only/cases.json not in the tree yet (core step)")
    def test_the_rendered_hook_command_refuses_and_allows_the_shared_cases(self):
        cases = json.loads(CASES.read_text())
        self.assertTrue(cases, "cases.json is empty")
        for profile in self.scripts:
            for case in cases:
                with self.subTest(profile=profile, case=case.get("name", case)):
                    payload = {"tool_name": case["tool_name"], "tool_input": case["tool_input"]}
                    r = self.run_hook(profile, payload)
                    if case["expect"] == "refuse":
                        self.assertEqual(r.returncode, 2, r.stderr)
                        self.assertIn("Browse", r.stderr)
                    else:
                        self.assertEqual(case["expect"], "allow", case.get("expect"))
                        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
