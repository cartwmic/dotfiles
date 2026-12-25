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

    def test_a_shebang_script_run_directly_importing_playwright_is_refused(self):
        path = write_script(self.home, "y.py", "#!/usr/bin/env python3\nimport playwright\n")
        self.assert_refused(self.run_command("./y.py", cwd=self.home), "direct shebang")

    def test_a_direct_node_script_requiring_puppeteer_is_refused(self):
        path = write_script(self.home, "u.js", "const p = require('puppeteer');\n")
        self.assert_refused(self.run_command("./u.js", cwd=self.home), "direct node")

    def test_the_automation_module_forms_are_refused(self):
        self.assert_refused(self.run_command("python3 -m playwright --version"), "-m playwright")
        self.assert_refused(self.run_command("python3 -m selenium"), "-m selenium")

    def test_the_extra_runner_forms_are_refused(self):
        self.assert_refused(self.run_command("uvx playwright --version"), "uvx")
        self.assert_refused(self.run_command("uv run playwright --version"), "uv run")
        self.assert_refused(self.run_command("pipx run playwright --version"), "pipx run")
        self.assert_refused(self.run_command("npx agent-browser open https://example.com"),
                            "agent-browser")
        self.assert_refused(self.run_command("npx @browserbasehq/stagehand"), "scoped stagehand")

    def test_the_runner_near_misses_are_allowed(self):
        self.assert_allowed(self.run_command("uv run pytest"), "uv run pytest")
        self.assert_allowed(self.run_command("python3 -m pytest"), "python -m pytest")
        self.assert_allowed(self.run_command("uvx black --check ."), "uvx black")
        self.assert_allowed(self.run_command("pip show playwright"), "pip show")

    def test_the_import_spellings_are_refused(self):
        self.assert_refused(self.run_command("python3 -c \"import sys; from playwright.sync_api import sync_playwright\""),
                            "import after semicolon")
        self.assert_refused(self.run_command("python3 -c \"import os, playwright\""), "import list")
        self.assert_refused(self.run_command("python3 -c \"__import__('playwright')\""), "__import__")
        self.assert_refused(self.run_command("python3 -c \"import importlib; importlib.import_module('playwright.sync_api')\""),
                            "importlib")
        self.assert_refused(self.run_command("safaridriver --port 4444"), "safaridriver")


    def test_python_m_is_read_as_python_reads_it(self):
        path = write_script(self.home, "t.py", "import playwright\n")
        for run in ("-m pytest", "-mpytest", "-Im unittest", "-IBm unittest", "-Wignore -Im unittest", "-m json.tool", "-m pytest -mpy_compile", "-m pytest -m py_compile"):
            with self.subTest(run=run):
                self.assert_refused(self.run_command("python3 %s %s" % (run, path)), "it may run the file")
        for run in ("-m py_compile", "-mpy_compile", "-Im py_compile", "-m compileall"):
            with self.subTest(run=run):
                self.assert_allowed(self.run_command("python3 %s %s" % (run, path)), "it only reads the file")


if __name__ == "__main__":
    unittest.main()
