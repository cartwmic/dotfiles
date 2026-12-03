"""c5: browser-driving MCP tools are refused: every mcp__t3-code__preview_* tool, the browser,
web and Electron tools of the rea server, and any MCP server whose name contains playwright,
puppeteer, selenium, chrome, chromium or browser except browse. mcp__browse__* is always
allowed; t3_preview_list and t3_preview_close are allowed."""
import unittest

from _runner import HookCase, cases


class McpToolCases(HookCase):

    def test_mcp_tool_rule_cases_through_the_real_hook(self):
        for case in cases(rule="mcp-tool"):
            with self.subTest(case=case["name"]):
                self.check_case(case)

    def test_every_mcp_refusal_names_the_tool_in_the_message_path(self):
        # the refusal goes through the same rule table; the fragment names the tool
        for case in cases(rule="mcp-tool", expect="refuse"):
            result = self.run_hook({"tool_name": case["tool_name"], "tool_input": case["tool_input"]})
            with self.subTest(case=case["name"]):
                self.assert_refused(result, case["name"])


if __name__ == "__main__":
    unittest.main()
