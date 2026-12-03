"""c1: a shell command that launches a browser or opens a web page is refused, and the allowed
names (agent-chrome, browse, mmdc, shx-note-image, the splunk-search helper) pass. Covers the
open -a/-b routes, http(s)/file:// and .html/.htm/.xhtml/.svg targets, gh browse and --web|-w,
xdg-open, osascript, python -m webbrowser, the browser binaries, sh -c recursion, and script
files (via read_text) that call webbrowser.open or run open/xdg-open on a URL or browser app.
"""
import unittest

import _runner
from _runner import HookCase, cases, write_script


class LaunchCases(HookCase):

    def test_launch_rule_cases_through_the_real_hook(self):
        for case in cases(rule="launch"):
            with self.subTest(case=case["name"]):
                self.check_case(case)


class LaunchScriptFiles(HookCase):

    def refuse_script(self, name, text, runner="python3"):
        path = write_script(self.home, name, text)
        self.assert_refused(self.run_command("%s %s" % (runner, path)), name)

    def test_a_script_that_calls_webbrowser_open_is_refused(self):
        self.refuse_script("wb.py", 'import webbrowser\nwebbrowser.open("https://example.com")\n')

    def test_a_script_that_runs_open_on_a_url_is_refused(self):
        self.refuse_script("w.sh", "open https://example.com\n", runner="sh")

    def test_a_script_that_runs_xdg_open_on_a_url_is_refused(self):
        self.refuse_script("w.sh", "xdg-open https://example.com\n", runner="bash")

    def test_a_script_that_opens_a_browser_app_is_refused(self):
        self.refuse_script("w.sh", 'open -a "Google Chrome"\n', runner="sh")

    def test_a_script_that_opens_an_html_file_is_refused(self):
        self.refuse_script("w.sh", "open report.html\n", runner="sh")

    def test_a_python_script_that_runs_open_through_os_system_is_refused(self):
        self.refuse_script("w.py", 'import os\nos.system("open https://example.com")\n')

    def test_a_script_that_only_mentions_a_url_is_allowed(self):
        path = write_script(self.home, "doc.py", 'URL = "https://example.com"\nprint("see docs")\n')
        self.assert_allowed(self.run_command("python3 %s" % path))

    def test_a_shell_script_that_only_cats_a_file_is_allowed(self):
        path = write_script(self.home, "ok.sh", "cat README.md\n")
        self.assert_allowed(self.run_command("sh %s" % path))


if __name__ == "__main__":
    unittest.main()
