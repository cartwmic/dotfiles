"""c6: ordinary work is not refused - rg playwright, a git commit message naming 127.0.0.1:9333,
gh pr create --body-file, running the guard's own tests, editing files in the dotfiles source,
curl https://api.github.com, browse status, mmdc and shx-note-image. Runs every allow case in
the shared cases file."""
import unittest

from _runner import HookCase, cases


class AllowedCases(HookCase):

    def test_every_allow_case_through_the_real_hook(self):
        allow = cases(expect="allow")
        self.assertGreater(len(allow), 20, "the allow set shrank")
        for case in allow:
            with self.subTest(case=case["name"]):
                self.check_case(case)

    def test_a_monitor_tool_command_is_judged_like_bash(self):
        self.assert_refused(self.run_command("open https://example.com", tool="Monitor"), "monitor")
        self.assert_allowed(self.run_command("browse status", tool="Monitor"), "monitor allow")

    def test_an_unknown_harness_value_still_judges_commands(self):
        self.assert_refused(self.run_command("open https://example.com", harness="nonsense"),
                            "nonsense harness refuses")


if __name__ == "__main__":
    unittest.main()
