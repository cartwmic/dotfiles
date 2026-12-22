"""Agent token-efficiency settings in the seat files and the T3 seat instances, rendered with the real chezmoi into a throwaway HOME.

- The builder seat's advisor runs on Opus 5.5 (`advisorModel` in seat-builder.json); no other seat file sets one.
- Helpers (sub-agents started with the Agent tool) default to Haiku 5.5 on the lead and builder instances (CLAUDE_CODE_SUBAGENT_MODEL), and on no other.
- The scout seat: a read-only Haiku 5.5 instance with an empty MCP file.

    python3 tests/t3-hub/test_token_cuts.py -v
"""
import json
import os
import subprocess
import unittest
from pathlib import Path

import test_t3_hub as base  # a module import, so the suite's own test classes are not collected a second time here
from test_t3_hub import (FIXTURE, FIZZY, HELPER_MODEL, HELPER_SEATS, KEEP, REPO, SCOUT_DENY, SEATS, UNUSED_TOOLS, WORKER_ENV, run_script)
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402

PROFILES = ("personal", "axon-work-computer")


def instances():
    """The provider instances the settings script writes on personal Linux, and the home they were rendered for."""
    script, home = base.LinuxSettingsTest().render()
    return json.loads(run_script(script, FIXTURE))["providerInstances"], home


class BuilderAdvisorModelTest(unittest.TestCase):

    @pruned
    def test_the_builder_instance_keeps_its_advisor_switched_on_and_the_global_advisor_is_unchanged(self):
        inst, _ = instances()
        self.assertNotIn("CLAUDE_CODE_DISABLE_ADVISOR_TOOL", [e["name"] for e in inst["seat-builder"]["environment"]])
        self.assertIn('.advisorModel = "claude-fable-5-2"', (REPO / "dot_claude/modify_settings.json.tmpl").read_text())


class ScoutSeatTest(unittest.TestCase):

    def test_the_scout_comes_after_the_reviewer_and_before_the_computer_seat(self):
        inst, _ = instances()
        names = [k for k in inst if k.startswith("seat-")]
        self.assertEqual(names[:len(SEATS)], list(SEATS))
        self.assertLess(names.index("seat-reviewer"), names.index("seat-scout"))
        self.assertLess(names.index("seat-scout"), names.index("seat-computer"))

    def test_the_mcp_file_holds_no_server(self):
        env = base.Env("personal")
        try:
            self.assertEqual(json.loads(env.render("dot_claude/fleet/mcp-scout.json.tmpl")), {"mcpServers": {}})
        finally:
            env.close()

    def test_the_scout_seat_file_and_mcp_file_are_managed_on_both_profiles(self):
        for profile in PROFILES:
            managed = set(base.fleet_chezmoi(profile, "managed", "--include=files").split())
            self.assertTrue({".claude/fleet/seat-scout.json", ".claude/fleet/mcp-scout.json"} <= managed, profile)

    def test_the_scout_file_does_not_deny_its_result_tool_and_its_hook_says_and_logs_the_refusal(self):
        """The rendered file on both profiles, with the real agent-refuse. `scripts/rules.py check` compares the hook's matcher and settings and runs its command
        with a missing and a broken agent-refuse; test_scout_t3_tools_binary.py runs the file under the installed Claude Code."""
        for profile in PROFILES:
            env = base.fleet_env(profile)
            try:
                seat = json.loads(env.render("dot_claude/fleet/seat-scout.json.tmpl"))
                # a deny wins over everything in Claude Code, so one that names the server or the tool would take the result tool away again
                self.assertEqual([d for d in seat["permissions"]["deny"] if d.startswith("mcp__")], [], profile)
                self.assertTrue(set(SCOUT_DENY) <= set(seat["permissions"]["deny"]), profile)
                # written out here: the template and rules.py both take the server and the tool from seats.json, so neither would see a wrong name there
                self.assertEqual(seat["hooks"]["PreToolUse"][0]["matcher"], "^mcp__t3-code__(?!t3_submit_output$)", profile)
                helper, log = env.home / ".local/bin/agent-refuse", env.home / "guard.jsonl"
                helper.parent.mkdir(parents=True, exist_ok=True)
                helper.write_text((REPO / "dot_local/bin/executable_agent-refuse").read_text())
                helper.chmod(0o755)
                done = subprocess.run(["/bin/sh", "-c", seat["hooks"]["PreToolUse"][0]["hooks"][0]["command"]], input="{}", capture_output=True, text=True, timeout=30,
                                      env=dict(os.environ, HOME=str(env.home), AGENT_HARNESS_GUARD_LOG=str(log)))
                self.assertEqual(done.returncode, 2, profile)
                self.assertIn("t3_submit_output", done.stderr)
                (row,) = map(json.loads, log.read_text().splitlines())
                self.assertEqual((row["action"], row["tool"], row["rule"], row["exit"]), ("refuse", "scout-seat", "t3-tool", 2))
            finally:
                env.close()


if __name__ == "__main__":
    unittest.main()
