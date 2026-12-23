"""c4: reading or copying browser cookies and profiles is refused - Cookies, Login Data or
Local State under a Chrome, Chromium, Brave or Edge profile, including
~/.local/share/agent-chrome-profile, whether a shell command or the Read tool touches them;
cp or rsync of a profile directory; --user-data-dir pointing at one. The splunk-search helper,
named exactly, is allowed."""
import unittest

from _runner import WORK, HookCase, cases


class ProfileCopyCases(HookCase):

    def test_profile_copy_rule_cases_through_the_real_hook(self):
        for case in cases(rule="profile-copy", profile=self.profile):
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

    def test_a_bare_wildcard_after_a_cd_outside_a_profile_is_allowed(self):
        # The cd folder joins no literal into the word, so the word still names no profile.
        for command in ("cd ~/.local/share/browse-only-enforce && ls */*",
                        "cd /tmp && cp */* /tmp/x",
                        "cd /tmp && case x in */*) echo y;; esac",
                        "cd /private/tmp/work && ls */*",
                        "cd /var/folders && ls */*",
                        "cd /usr/local && ls */*",
                        "cd ~/repo/src && ls */*",
                        "cd $HOME/repo && ls */*"):
            with self.subTest(command=command):
                self.assert_allowed(self.run_command(command), command)

    def test_a_bare_wildcard_after_a_cd_into_a_profile_is_refused(self):
        # From inside a profile the bare word names profile contents.
        for command in ("cd ~/Library/Cookies && ls */*",
                        "cd ~/Library/Application\\ Support/Google/Chrome && ls */*",
                        "cd ~/Library/Application\\ Support/Google/Chrome && cat */Cookies"):
            with self.subTest(command=command):
                self.assert_refused(self.run_command(command), command)

    def test_a_bare_wildcard_after_a_cd_above_a_profile_is_refused(self):
        # From a folder that holds a profile dir, `*/*` reaches the profile's contents, in
        # whatever spelling the folder is written (case, the Data volume, another user's home).
        home = str(self.home)
        chrome_parent = "/Library/Application\\ Support/Google"
        for command in ("cd ~/Library && ls *",
                        "cd ~/Library && ls */*",
                        "cd ~" + chrome_parent + " && cp -r */* /tmp/x",
                        "cd " + home.upper() + chrome_parent + " && cp -r */* /tmp/x",
                        "cd /System/Volumes/Data" + home + chrome_parent + " && cp -r */* /tmp/x",
                        "cd /Users/other" + chrome_parent + " && cp -r */* /tmp/x",
                        "cd /users/other/Library && ls *"):
            with self.subTest(command=command):
                self.assert_refused(self.run_command(command), command)

    def test_a_bare_wildcard_after_a_cd_to_a_home_or_above_homes_is_refused(self):
        # A profile dir starts right after a home, so these folders reach profiles by wildcards alone.
        home = str(self.home)
        for command in ("cd /users/other && cp -r */* /tmp/x",
                        "cd /Users/other && cp -r */* /tmp/x",
                        "cd /home/other && cp -r */*/* /tmp/x",
                        "cd /Users && cp -r */*/*/* /tmp/x",
                        "cd /home && cp -r */*/*/* /tmp/x",
                        "cd /Users/other/.. && cp -r */*/*/* /tmp/x",
                        "cd /tmp/../Users/other && cp -r */*/* /tmp/x",
                        "cd /Volumes/External/work && cp -r */* /tmp/x",
                        "cd /USERS/other && cp -r */* /tmp/x",
                        "cd /System/Volumes/Data" + home + " && cp -r */* /tmp/x",
                        "cd /System/Volumes/Data && cp -r */*/*/*/* /tmp/x",
                        "cd /var/root && cp -r */* /tmp/x",
                        "cd /private/var/root && cp -r */* /tmp/x",
                        "cd /System/Volumes/Data/private/var/root && cp -r */* /tmp/x",
                        "cd '/Volumes/Macintosh HD/Users/other' && cp -r */*/* /tmp/x",
                        "cd '/Volumes/Macintosh HD/Users' && cp -r */*/*/* /tmp/x",
                        "cd '/Volumes/Macintosh HD'" + home + " && cp -r */*/* /tmp/x",
                        "cd '/Volumes/Macintosh HD' && cp -r */*/*/*/* /tmp/x"):
            with self.subTest(command=command):
                self.assert_refused(self.run_command(command), command)

    def test_a_word_with_a_literal_after_a_cd_still_names_a_profile(self):
        for command in ("cd ~/Library && cp -r Cookies /tmp/x",
                        "cd ~ && cp -r Li*/Co* /tmp/x",
                        "cd ~/Library && cat Cookies/*"):
            with self.subTest(command=command):
                self.assert_refused(self.run_command(command), command)

    def test_short_wildcards_with_a_literal_still_name_a_profile(self):
        for command in ("cp -r ~/Li*/Co* /tmp/x",
                        "cat ~/Li*/Co*/Cookies.binarycookies",
                        "cp ~/*/*/*/*/Default/Cookies /tmp/x",
                        "cp -r ~/.c*/go* /tmp/x",
                        "cd ~/Li* && cp -r Co* /tmp/x"):
            with self.subTest(command=command):
                self.assert_refused(self.run_command(command), command)


class WorkProfileCopyCases(ProfileCopyCases):
    """The work computer keeps the rule as it was."""
    profile = WORK


if __name__ == "__main__":
    unittest.main()
