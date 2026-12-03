"""c2: Playwright, Puppeteer, Selenium, chromedriver, browser-harness and friends are refused
when run as a command (npx playwright), imported in inline code (-c, -e, a heredoc), or
imported by a script file that is run (python3 x.py, node x.js). A mention in an argument,
a doc or a log line is not a hit."""
import unittest

from _runner import HookCase, cases, write_script


class AutomationCases(HookCase):

    def test_automation_rule_cases_through_the_real_hook(self):
        for case in cases(rule="automation"):
            with self.subTest(case=case["name"]):
                self.check_case(case)

    def test_a_python_heredoc_importing_selenium_is_refused(self):
        command = "python3 - <<'EOF'\nimport selenium\nprint(selenium.__name__)\nEOF"
        self.assert_refused(self.run_command(command), "heredoc selenium")

    def test_a_python_script_importing_playwright_is_refused(self):
        path = write_script(self.home, "scrape.py",
                            "from playwright.sync_api import sync_playwright\n")
        self.assert_refused(self.run_command("python3 %s" % path), "script playwright")

    def test_a_node_script_requiring_puppeteer_is_refused(self):
        path = write_script(self.home, "scrape.js", "const p = require('puppeteer');\n")
        self.assert_refused(self.run_command("node %s" % path), "script puppeteer")

    def test_a_node_script_requiring_fs_is_allowed(self):
        path = write_script(self.home, "ok.js", "require('fs');\n")
        self.assert_allowed(self.run_command("node %s" % path), "script fs")


if __name__ == "__main__":
    unittest.main()
