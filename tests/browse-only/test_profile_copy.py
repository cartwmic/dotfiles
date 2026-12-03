"""c4: reading or copying browser cookies and profiles is refused - Cookies, Login Data or
Local State under a Chrome, Chromium, Brave or Edge profile, including
~/.local/share/agent-chrome-profile, whether a shell command or the Read tool touches them;
cp or rsync of a profile directory; --user-data-dir pointing at one. The splunk-search helper,
named exactly, is allowed."""
import unittest

from _runner import HookCase, cases


class ProfileCopyCases(HookCase):

    def test_profile_copy_rule_cases_through_the_real_hook(self):
        for case in cases(rule="profile-copy"):
            with self.subTest(case=case["name"]):
                self.check_case(case)

    def test_the_splunk_search_helper_is_allowed_by_its_exact_name(self):
        command = "~/.local/share/agent-skills-local/splunk-search/scripts/splunk-search 'index=main | head 5'"
        self.assert_allowed(self.run_command(command), "splunk-search")


if __name__ == "__main__":
    unittest.main()
