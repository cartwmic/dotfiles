"""dot_claude/modify_settings.json.tmpl wires the browse-only guard (a PreToolUse hook on Bash, Monitor,
Read and every mcp__ tool) into ~/.claude/settings.json on both desktop profiles, replaces a stale copy of it, and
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
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT / "tests/support"))
import _runner  # noqa: E402
import old_suite  # noqa: E402
SETTINGS = ROOT / "dot_claude/modify_settings.json.tmpl"
MARKER = 'g="$HOME/.local/share/agent-harness/hooks/browse_only_hook.py";'
MATCHER = "Bash|Monitor|Read|mcp__.*"
MATCHER_BEFORE = "Bash|Monitor|Write|Edit|MultiEdit|NotebookEdit|Read|mcp__.*"  # until 2026-12-24
MATCHED = ["Bash", "Monitor", "Read", "mcp__t3-code__preview_open", "mcp__rea__inspect_web_page"]
UNMATCHED = ["Glob", "Write", "Edit", "MultiEdit", "NotebookEdit"]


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
        cls.commands = {}
        cls.homes = {}
        cls.states = {}
        for profile in ("personal", "axon-work-computer"):
            cls.scripts[profile] = cls.tmp / ("modify-" + profile)
            cls.scripts[profile].write_text(render(profile))
            home = cls.tmp / ("home-" + profile)
            state = cls.tmp / ("state-" + profile)
            deployed = home / ".local/share/agent-harness/hooks"
            deployed.mkdir(parents=True, exist_ok=True)
            state.mkdir(parents=True, exist_ok=True)
            for name in ("browse_only_hook.py", "browse_only.py"):
                shutil.copy(_runner.hook_of(profile).with_name(name), deployed / name)
            cls.homes[profile] = home
            cls.states[profile] = state
            r = subprocess.run(["sh", str(cls.scripts[profile])], input="{}", capture_output=True, text=True, timeout=30)
            assert r.returncode == 0, r.stderr
            cls.commands[profile] = browse_guards(json.loads(r.stdout))[0][1]

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp)

    def modify(self, profile, settings):
        r = subprocess.run(["sh", str(self.scripts[profile])], input=json.dumps(settings), capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def run_hook(self, profile, payload, force_subprocess=False):
        """Run the rendered browse-only hook command with HOME and XDG_STATE_HOME in a scratch dir and the clone's
        hook scripts deployed where chezmoi would deploy them (see module docstring)."""
        raw = json.dumps(payload)
        if old_suite.OLD or force_subprocess:
            return subprocess.run(["sh", "-c", self.commands[profile]], input=raw, capture_output=True, text=True, timeout=30,
                                  env=dict(os.environ, HOME=str(self.homes[profile]), XDG_STATE_HOME=str(self.states[profile])))
        return _runner.run_hook_inproc(raw, harness="claude", home=self.homes[profile], state=self.states[profile], profile=profile)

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

    def test_settings_with_the_entry_for_file_edits_get_the_new_one_in_its_place(self):
        for profile in self.scripts:
            with self.subTest(profile=profile):
                now = self.modify(profile, {})
                before = json.loads(json.dumps(now).replace(json.dumps(MATCHER)[1:-1], MATCHER_BEFORE))
                self.assertEqual([m for m, _ in browse_guards(before)], [MATCHER_BEFORE])
                self.assertEqual(self.modify(profile, before), now)

    def test_the_rendered_hook_command_refuses_and_allows_the_shared_cases(self):
        for profile in self.scripts:
            seen_expect = set()
            for case in _runner.cases(profile=profile):
                with self.subTest(profile=profile, case=case.get("name", case)):
                    payload = {"tool_name": case["tool_name"], "tool_input": case["tool_input"]}
                    first = case["expect"] not in seen_expect
                    seen_expect.add(case["expect"])
                    r = self.run_hook(profile, payload, force_subprocess=first)
                    if case["expect"] == "refuse":
                        self.assertEqual(r.returncode, 2, r.stderr)
                        self.assertIn("Browse", r.stderr)
                    else:
                        self.assertEqual(case["expect"], "allow", case.get("expect"))
                        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
