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

    def test_the_server_name_test_ignores_case(self):
        for name in ("mcp__claude_ai_Claude_in_Chrome__navigate", "mcp__Claude_in_Chrome__navigate",
                     "mcp__Playwright__browser_navigate", "mcp__Chrome_DevTools__x"):
            self.assert_refused(self.run_hook({"tool_name": name, "tool_input": {}}), name)

    def test_a_browse_near_miss_server_is_refused(self):
        for name in ("mcp__browse-alt__execute", "mcp__browserbase__x"):
            self.assert_refused(self.run_hook({"tool_name": name, "tool_input": {}}), name)

    def test_the_t3_list_and_close_pair_is_allowed(self):
        for server in ("t3-code", "t3_code"):
            self.assert_allowed(self.run_hook({"tool_name": f"mcp__{server}__t3_preview_list", "tool_input": {}}),
                                f"{server} t3_preview_list")
            self.assert_allowed(self.run_hook({"tool_name": f"mcp__{server}__t3_preview_close", "tool_input": {}}),
                                f"{server} t3_preview_close")

    def test_codex_underscore_t3_server_and_deferred_tool_call_are_refused(self):
        for payload in (
            {"tool_name": "mcp__t3_code__preview_open", "tool_input": {"url": "https://example.com"}},
            {"tool_name": "mcp__t3_code__tool_call", "tool_input": {"name": "preview_open", "arguments": {"url": "https://example.com"}}},
            {"tool_name": "mcp__t3-code__tool_call", "tool_input": {"name": "preview_open", "arguments": {"url": "https://example.com"}}},
        ):
            with self.subTest(payload=payload):
                self.assert_refused(self.run_hook(payload), payload["tool_name"])
        for payload in (
            {"tool_name": "mcp__t3_code__tool_call", "tool_input": {"name": "t3_preview_close", "arguments": {}}},
            {"tool_name": "mcp__t3_code__tool_call", "tool_input": {"name": "t3_thread_read", "arguments": {"threadId": "x"}}},
        ):
            with self.subTest(payload=payload):
                self.assert_allowed(self.run_hook(payload), payload["tool_name"])


if __name__ == "__main__":
    unittest.main()
