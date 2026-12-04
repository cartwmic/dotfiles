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

    def test_the_other_browsers_profiles_are_refused(self):
        self.assert_refused(self.run_command(
            "cp ~/Library/Application\\ Support/Firefox/Profiles/abc.default/cookies.sqlite /tmp/c"),
            "firefox cookies")
        self.assert_refused(self.run_command("cp ~/Library/Cookies/Cookies.binarycookies /tmp/c"),
                            "binarycookies")
        self.assert_refused(self.run_command(
            "cp ~/Library/Application\\ Support/Arc/User\\ Data/Default/Cookies /tmp/c"), "arc")
        self.assert_refused(self.run_command(
            "cp ~/Library/Application\\ Support/Vivaldi/Default/Cookies /tmp/c"), "vivaldi")

    def test_case_and_glob_and_dotdot_spellings_are_refused(self):
        self.assert_refused(self.run_command(
            "sqlite3 ~/library/application\\ support/google/chrome/Default/Cookies 'select 1'"),
            "lowercase path")
        self.assert_refused(self.run_command(
            "cp ~/Library/Application\\ Support/Google/Chr*/Default/Cookies /tmp/c"), "glob prefix")
        self.assert_refused(self.run_command(
            "cp ~/Library/Application\\ Support/Google/*/Default/Cookies /tmp/c"), "glob component")
        self.assert_refused(self.run_hook({"tool_name": "Read", "tool_input": {
            "file_path": "~/Desktop/../Library/Application Support/Google/Chrome/Default/Cookies"}}),
            "read dotdot")

    def test_a_profile_dir_under_another_user_is_refused(self):
        self.assert_refused(self.run_command(
            "sqlite3 '/Users/someone/Library/Application Support/Google/Chrome/Default/Cookies' 'select 1'"),
            "other user")

    def test_a_relative_name_after_cd_is_resolved(self):
        self.assert_refused(self.run_command(
            "cd ~/Library/Application\\ Support/Google/Chrome && cp Default/Cookies /tmp/c"),
            "cd then cp")

    def test_the_browser_cookie_keychain_key_is_refused_but_others_allowed(self):
        self.assert_refused(self.run_command("security find-generic-password -wa 'Chrome Safe Storage'"),
                            "safe storage")
        self.assert_allowed(self.run_command("security find-generic-password -wa 'My Service'"),
                            "other key")


    def test_a_bare_wildcard_path_names_no_profile(self):
        # `case */*)` in a script (pr-open has one) must not read as Library/Cookies.
        for command in ("cp */* /tmp/x", "ls */*/*", "case $x in */*) echo y;; esac"):
            with self.subTest(command=command):
                self.assert_allowed(self.run_command(command), command)

    def test_short_wildcards_with_a_literal_still_name_a_profile(self):
        for command in ("cp -r ~/Li*/Co* /tmp/x",
                        "cat ~/Li*/Co*/Cookies.binarycookies",
                        "cp ~/*/*/*/*/Default/Cookies /tmp/x",
                        "cp -r ~/.c*/go* /tmp/x",
                        "cd ~/Li* && cp -r Co* /tmp/x"):
            with self.subTest(command=command):
                self.assert_refused(self.run_command(command), command)


if __name__ == "__main__":
    unittest.main()
