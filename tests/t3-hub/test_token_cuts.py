"""Builder and scout fleet files rendered with chezmoi into a throwaway home."""
import json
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


if __name__ == "__main__":
    unittest.main()
