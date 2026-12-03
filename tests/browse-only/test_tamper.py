"""c8: an agent action that would remove or rewrite the live guard, its hook files, or the live
settings files that hold its hook entry is refused: Write/Edit/MultiEdit/NotebookEdit of those
files, and a shell command that writes, redirects, runs sed -i on, moves or removes them, or an
interpreter writing them. The whole live files are covered, not only the guard's entry. Edits
to the chezmoi source and the clone are allowed."""
import unittest

from _runner import HookCase, cases, write_script


class TamperCases(HookCase):

    def test_tamper_rule_cases_through_the_real_hook(self):
        for case in cases(rule="tamper"):
            with self.subTest(case=case["name"]):
                self.check_case(case)

    def test_a_python_heredoc_writing_the_live_settings_is_refused(self):
        command = ('python3 - <<\'EOF\'\n'
                   'open("$HOME/.claude/settings.json", "w").write("{}")\n'
                   'EOF')
        self.assert_refused(self.run_command(command), "heredoc write")

    def test_a_python_script_writing_the_live_settings_is_refused(self):
        path = write_script(self.home, "w.py",
                            'open("$HOME/.claude/settings.json", "w").write("{}")\n')
        self.assert_refused(self.run_command("python3 %s" % path), "script write")

    def test_a_python_script_reading_the_live_settings_is_allowed(self):
        path = write_script(self.home, "r.py",
                            'print(open("$HOME/.claude/settings.json").read())\n')
        self.assert_allowed(self.run_command("python3 %s" % path), "script read")


if __name__ == "__main__":
    unittest.main()
