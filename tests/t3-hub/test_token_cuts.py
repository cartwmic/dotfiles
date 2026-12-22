"""Builder and scout fleet files rendered with chezmoi into a throwaway home."""
import json
import os
import subprocess
import unittest

import test_t3_hub as base  # a module import, so the suite's own test classes are not collected a second time here

PROFILES = ("personal", "axon-work-computer")


class BuilderAdvisorModelTest(unittest.TestCase):
    def test_fleet_advisor_setting_stays_separate_from_the_default_provider(self):
        env = base.Env("personal")
        try:
            settings = json.loads(env.render("dot_claude/fleet/seat-builder.json.tmpl"))
            self.assertEqual(settings["advisorModel"], "claude-opus-5-5")
            self.assertIn('.advisorModel = "claude-fable-5-2"', (base.REPO / "dot_claude/modify_settings.json.tmpl").read_text())
        finally:
            env.close()


class ScoutSeatTest(unittest.TestCase):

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
