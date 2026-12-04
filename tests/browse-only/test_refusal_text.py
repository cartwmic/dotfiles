"""c10: every refusal message names Browse and gives the recovery steps: run browse status;
if it is down run agent-chrome, then browse status; if still down, stop and tell your lead.
One refusal per rule id is checked, and no refusal echoes the command."""
import unittest

from _runner import HookCase, cases


RECOVERY = ("Run `browse status`; if it is down run `agent-chrome`, then `browse status`; "
            "if it is still down, stop and tell your lead.")


class RefusalTextCases(HookCase):

    def test_every_rule_refuses_with_the_browse_message_and_recovery_steps(self):
        seen = set()
        for case in cases(expect="refuse"):
            if case["rule"] in seen:
                continue
            seen.add(case["rule"])
            result = self.run_hook({"tool_name": case["tool_name"], "tool_input": case["tool_input"]})
            with self.subTest(rule=case["rule"]):
                self.assert_refused(result, case["name"])
                self.assertIn("Browse", result.stderr)
                self.assertIn(RECOVERY, result.stderr)
        self.assertEqual(seen, {"launch", "automation", "debug-port", "profile-copy",
                                "mcp-tool", "tamper"})

    def test_a_refusal_does_not_echo_the_command(self):
        command = 'open -a "Google Chrome" /tmp/SECRET-TOKEN-42.txt'
        result = self.run_command(command)
        self.assert_refused(result)
        self.assertNotIn("SECRET-TOKEN-42", result.stderr)


if __name__ == "__main__":
    unittest.main()
