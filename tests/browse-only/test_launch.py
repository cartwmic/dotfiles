"""c1: a shell command that launches a browser or opens a web page is refused, and the allowed
names (browse, mmdc, shx-note-image, the splunk-search helper) pass. Covers the
open -a/-b routes, http(s)/file:// and .html/.htm/.xhtml/.svg targets, gh browse and --web|-w,
xdg-open, osascript, python -m webbrowser, the browser binaries, sh -c recursion, and script
files (via read_text) that call webbrowser.open or run open/xdg-open on a URL or browser app.
"""
import unittest

import _runner
from _runner import WORK, HookCase, cases, write_script


class LaunchCases(HookCase):

    def test_launch_rule_cases_through_the_real_hook(self):
        for case in cases(rule="launch", profile=self.profile):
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

    def test_an_indented_subprocess_open_in_a_script_is_refused(self):
        # the launch shape sits inside a function, not at column 0
        path = write_script(self.home, "z.py",
                            'import subprocess\n\n\n'
                            'def go():\n'
                            '    subprocess.run("open https://example.com", shell=True)\n')
        self.assert_refused(self.run_command("python3 %s" % path), "indented subprocess open")

    def test_a_script_run_directly_by_path_is_refused(self):
        path = write_script(self.home, "x.sh", "#!/bin/sh\nopen https://example.com\n")
        self.assert_refused(self.run_command("./x.sh", cwd=self.home), "direct ./x.sh")
        self.assert_refused(self.run_command(path), "direct absolute path")

    def test_a_direct_script_that_only_cats_is_allowed(self):
        path = write_script(self.home, "ok.sh", "#!/bin/sh\ncat README.md\n")
        self.assert_allowed(self.run_command("./ok.sh", cwd=self.home), "direct cat")

    def test_a_binary_run_by_absolute_path_is_allowed(self):
        self.assert_allowed(self.run_command("/bin/echo hi"), "absolute echo")

    def test_eval_of_a_literal_is_recursed_like_sh_c(self):
        self.assert_refused(self.run_command('eval "open -a Safari"'), "eval")
        self.assert_allowed(self.run_command('eval "echo hi"'), "eval allow")

    def test_an_arch_wrapped_browser_binary_is_refused(self):
        self.assert_refused(self.run_command("arch -arm64 /Applications/Safari.app/Contents/MacOS/Safari https://example.com"),
                            "arch wrapped")

    def test_a_webloc_target_is_refused(self):
        self.assert_refused(self.run_command("open ~/x.webloc"), "webloc")

    def test_qlmanage_preview_of_a_web_page_is_refused(self):
        self.assert_refused(self.run_command("qlmanage -p index.html"), "qlmanage")
        self.assert_allowed(self.run_command("qlmanage -p diagram.png"), "qlmanage allow")

    def test_shortcuts_run_of_a_url_shortcut_is_refused(self):
        self.assert_refused(self.run_command("shortcuts run 'Open URL'"), "shortcuts")
        self.assert_allowed(self.run_command("shortcuts run 'Build Notes'"), "shortcuts allow")

    def test_a_jxa_application_object_is_refused(self):
        self.assert_refused(self.run_command("osascript -l JavaScript -e "
                                             "'Application(\"Safari\").openLocation(\"https://x\")'"),
                            "jxa")

    def test_node_child_process_open_is_refused(self):
        self.assert_refused(self.run_command("node -e \"require('child_process').exec('open https://example.com')\""),
                            "node exec")
        self.assert_refused(self.run_command("node -e \"require('child_process').execFile('open', ['https://example.com'])\""),
                            "node execFile")

    def test_webbrowser_alias_and_from_import_calls_are_refused(self):
        self.assert_refused(self.run_command("python3 -c \"import webbrowser as w; w.open('https://example.com')\""),
                            "alias")
        self.assert_refused(self.run_command("python3 -c \"from webbrowser import open; open('https://example.com')\""),
                            "from import")
        self.assert_allowed(self.run_command("python3 -c \"import webbrowser; print(webbrowser.__name__)\""),
                            "mention allow")

    def test_the_webbrowser_module_is_refused_in_the_spaced_and_attached_forms(self):
        self.assert_refused(self.run_command("python3 -m webbrowser https://example.com"), "spaced -m webbrowser")
        self.assert_refused(self.run_command("python3 -mwebbrowser https://example.com"), "attached -mwebbrowser")
        self.assert_refused(self.run_command("python3 -Im webbrowser https://example.com"), "bundled -Im webbrowser")
        self.assert_refused(self.run_command("python3 -Bmwebbrowser https://example.com"), "bundled -Bmwebbrowser")


class WorkLaunchScriptFiles(LaunchScriptFiles):
    """The work computer keeps the rule as it was."""
    profile = WORK


if __name__ == "__main__":
    unittest.main()
