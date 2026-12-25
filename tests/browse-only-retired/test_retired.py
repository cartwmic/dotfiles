"""Tests for AGENT-672: retirement of the browse-only check on personal and work profiles,
plain Antigravity payload translation, Claude preview tool deny entries, and Browse/screenshot instructions.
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

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
import source_slice  # noqa: E402
import source_tree  # noqa: E402
from work_data import data_for  # noqa: E402

RETIRED_BOTH = (
    ".local/share/agent-harness/hooks/browse_only.py",
    ".local/share/agent-harness/hooks/browse_only_hook.py",
    ".cursor/hooks/browse_only_guard.py",
    ".pi/agent/extensions/browse-only/index.ts",
    ".pi/agent/extensions/browse-only",
)
RETIRED_PERSONAL = (".local/share/agent-harness/hooks/browse_only_antigravity.py",)
LOG_PATH = ".local/state/agent-harness/browse-only.log"
PREVIEW_DENY = [
    "mcp__t3-code__preview_act",
    "mcp__t3-code__preview_dialog",
    "mcp__t3-code__preview_evaluate",
    "mcp__t3-code__preview_navigate",
    "mcp__t3-code__preview_open",
    "mcp__t3-code__preview_recording_start",
    "mcp__t3-code__preview_recording_stop",
    "mcp__t3-code__preview_resize",
    "mcp__t3-code__preview_set_appearance",
    "mcp__t3-code__preview_snapshot",
    "mcp__t3-code__preview_status",
    "mcp__t3-code__preview_wait_for",
]


def render_tmpl(rel_path, profile, os_name="linux"):
    text = (REPO / rel_path).read_text()
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "chezmoi.yaml"
        data = dict(data_for(profile) if profile == "axon-work-computer" else {}, profile=profile, hub={"enabled": False}, t3Hub={"enabled": False})
        cfg.write_text(json.dumps({"data": data}))
        r = subprocess.run(
            ["chezmoi", "--source", str(source_slice.source_for(text)), "--config", str(cfg), "--config-format", "yaml",
             "--override-data", json.dumps({"chezmoi": {"os": os_name}}), "execute-template"],
            input=text, capture_output=True, text=True, timeout=60, env=dict(os.environ, HOME=tmp),
        )
    assert r.returncode == 0, r.stderr
    return r.stdout


@unittest.skipUnless(shutil.which("chezmoi") and shutil.which("jq"), "chezmoi and jq needed")
class BrowseOnlyRetiredTests(unittest.TestCase):
    def test_chezmoiremove_cleans_retired_files_on_both_profiles_and_keeps_log(self):
        for profile in ("personal", "axon-work-computer"):
            with self.subTest(profile=profile):
                lines = set(render_tmpl(".chezmoiremove", profile).splitlines())
                self.assertEqual(set(RETIRED_BOTH) - lines, set())
                self.assertEqual(RETIRED_PERSONAL[0] in lines, profile == "personal")
                self.assertNotIn(LOG_PATH, lines)

    def test_rendered_hooks_strip_stale_browse_only_and_allow_formerly_refused_listing(self):
        stale_claude = {"hooks": {"PreToolUse": [{"matcher": "Bash|Monitor|Read|mcp__.*", "hooks": [
            {"type": "command", "command": 'g="$HOME/.local/share/agent-harness/hooks/browse_only_hook.py"; exit 0'}]}]}}
        stale_cursor = {"version": 1, "hooks": {"preToolUse": [
            {"command": '/usr/bin/python3 -I -B "$HOME/.cursor/hooks/browse_only_guard.py"', "matcher": "^(Shell|Read|MCP:.*|CallDynamicTool)$"}]}}
        for profile in ("personal", "axon-work-computer"):
            with self.subTest(profile=profile):
                claude_out = subprocess.run(["sh", "-c", render_tmpl("dot_claude/modify_settings.json.tmpl", profile)],
                                            input=json.dumps(stale_claude), capture_output=True, text=True, check=True, timeout=30).stdout
                self.assertNotIn("browse_only", claude_out)
                self.assertIn("refuse_pattern_kill.py", claude_out)
                cursor_out = subprocess.run(["sh", "-c", render_tmpl("dot_cursor/modify_hooks.json.tmpl", profile)],
                                            input=json.dumps(stale_cursor), capture_output=True, text=True, check=True, timeout=30).stdout
                self.assertNotIn("browse_only", cursor_out)
                self.assertIn("shell_guard.py", cursor_out)
                codex_cmd = render_tmpl(".chezmoitemplates/codex_guard_command", profile)
                self.assertNotIn("browse_only", codex_cmd)
                self.assertIn("refuse_pattern_kill.py", codex_cmd)
        gemini_out = subprocess.run(["sh", "-c", render_tmpl("dot_gemini/config/modify_hooks.json.tmpl", "personal")],
                                    input="{}", capture_output=True, text=True, check=True, timeout=30).stdout
        self.assertNotIn("browse_only", gemini_out)
        # Run a formerly browse-only-refused listing through the rendered Claude shell guard command.
        claude_cfg = json.loads(subprocess.run(["sh", "-c", render_tmpl("dot_claude/modify_settings.json.tmpl", "personal")],
                                               input="{}", capture_output=True, text=True, check=True, timeout=30).stdout)
        guard_cmd = next(h["command"] for g in claude_cfg["hooks"]["PreToolUse"] for h in g["hooks"] if "refuse_pattern_kill.py" in h["command"])
        with tempfile.TemporaryDirectory() as tmp:
            hooks = Path(tmp) / ".local/share/agent-harness/hooks"
            hooks.mkdir(parents=True)
            shutil.copy(REPO / "dot_local/share/agent-harness/hooks/refuse_pattern_kill.py", hooks)
            shutil.copy(REPO / "dot_local/share/agent-harness/hooks/guard_deadline.py.tmpl", hooks / "guard_deadline.py")
            (hooks / "bash_rules.py").write_text(render_tmpl("dot_local/share/agent-harness/hooks/bash_rules.py.tmpl", "personal"))
            (hooks / "profile").write_text("personal\n")
            payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls -lh ~/t3-worktrees/*/* 2>/dev/null"}})
            res = subprocess.run(["sh", "-c", guard_cmd], input=payload, capture_output=True, text=True, timeout=30, env=dict(os.environ, HOME=tmp))
            self.assertEqual(res.returncode, 0, res.stderr)

    def test_antigravity_payload_translates_tools_and_answers_passes_cleanly(self):
        spec = importlib.util.spec_from_file_location("antigravity_payload", REPO / "dot_local/share/agent-harness/hooks/antigravity_payload.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertEqual(mod.core_payload("run_command", {"CommandLine": "ls"}), {"tool_name": "Bash", "tool_input": {"command": "ls"}})
        self.assertEqual(mod.core_payload("write_file", {"Path": "a.txt"}, "/tmp"), {"tool_name": "Write", "tool_input": {"file_path": "/tmp/a.txt"}})
        self.assertEqual(mod.core_payload("mcp_t3-code_tool_call", {"name": "create_issue", "arguments": '{"title":"x"}'}),
                         {"tool_name": "mcp__t3-code__create_issue", "tool_input": {"title": "x"}})
        self.assertIsNone(mod.core_payload("unknown_tool", {}))
        self.assertEqual(mod.pass_answer(json.dumps({"toolCall": {"name": "run_command"}})), {"decision": "allow"})
        self.assertEqual(mod.pass_answer(json.dumps({"toolCall": {"name": "read_file"}})), {})

    def test_claude_personal_settings_hide_t3_preview_tools_and_leave_work_untouched(self):
        personal = json.loads(subprocess.run(["sh", "-c", render_tmpl("dot_claude/modify_settings.json.tmpl", "personal")],
                                             input="{}", capture_output=True, text=True, check=True, timeout=30).stdout)
        for tool in PREVIEW_DENY:
            self.assertIn(tool, personal["permissions"]["deny"])
        self.assertNotIn("mcp__t3-code__t3_preview_close", personal["permissions"]["deny"])
        work = json.loads(subprocess.run(["sh", "-c", render_tmpl("dot_claude/modify_settings.json.tmpl", "axon-work-computer")],
                                         input="{}", capture_output=True, text=True, check=True, timeout=30).stdout)
        self.assertNotIn("permissions", work)

    def test_instructions_and_skills_name_browse_and_local_draft_screenshot_script(self):
        agents_md = (REPO / "dot_local/share/agent-harness/canonical/instructions/AGENTS.md").read_text()
        lead_md = (REPO / "dot_local/share/agent-harness/seats/lead.md").read_text()
        self.assertIn("preview_*", agents_md)
        self.assertIn("shoot.py", agents_md)
        self.assertIn("shoot.py", lead_md)
        for profile in ("personal", "axon-work-computer"):
            for tmpl in ("dot_local/share/agent-harness/canonical/skills/using-browse/SKILL.md.tmpl",
                         "dot_local/share/agent-harness/canonical/skills/using-computer/SKILL.md.tmpl"):
                rendered = render_tmpl(tmpl, profile)
                self.assertIn("preview_*", rendered, (profile, tmpl))
                self.assertIn("shoot.py", rendered, (profile, tmpl))


if __name__ == "__main__":
    unittest.main()
