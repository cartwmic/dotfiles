"""history_signals.py, markdown form: a signal commit's line shows at most 6 of its files, and past 6 ends with " +N more" (N = the files left out).
Each test reads the real report of a real git repo.
Run: python3 -m unittest discover -s tests/distilling-requirements"""
import shutil
import tempfile
import unittest

import runlog_support  # first: keeps the run out of the real log
import test_requirements_v2 as T

NAMES = ["f%d.txt" % n for n in range(1, 9)]


class SignalFilesShownTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        def build(repo):
            T.commit(repo, {n: "0\n" for n in NAMES}, "initial import")
            for count, subject in ((6, "fix: six files"), (7, "fix: seven files"), (8, "fix: eight files")):
                T.commit(repo, {n: "%s\n" % subject for n in NAMES[:count]}, subject)
        cls.template, _ = T.build_fixture_repo(build)

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = T.copy_fixture_repo(self.template, self.tmp)
        self.no_gh = T.fake_gh(self.tmp)[1]

    def files_part(self, subject, *args):
        code, out, err = T.script("history_signals.py", self.repo, "--no-gh", *args, path=self.no_gh)
        self.assertEqual(code, 0, err)
        lines = [line for line in out.splitlines() if " " + subject + " | files: " in line]
        self.assertEqual(len(lines), 1, out)
        return lines[0].split(" | files: ", 1)[1]

    def test_a_commit_with_exactly_6_files_shows_all_6_and_no_suffix(self):
        self.assertEqual(self.files_part("fix: six files"), ", ".join(NAMES[:6]))

    def test_a_commit_with_7_files_shows_6_and_says_1_more(self):
        self.assertEqual(self.files_part("fix: seven files"), ", ".join(NAMES[:6]) + " +1 more")

    def test_a_commit_with_8_files_shows_6_and_says_2_more(self):
        self.assertEqual(self.files_part("fix: eight files"), ", ".join(NAMES[:6]) + " +2 more")

    def test_the_files_shown_are_the_ones_in_scope_so_the_count_left_out_is_too(self):
        # 8 files touched, 7 of them under the scope: the 7th is the 1 left out.
        scoped = self.files_part("fix: eight files", "--scope", "f1.txt", "--scope", "f2.txt", "--scope", "f3.txt", "--scope", "f4.txt", "--scope", "f5.txt", "--scope", "f6.txt", "--scope", "f7.txt")
        self.assertEqual(scoped, ", ".join(NAMES[:6]) + " +1 more")


if __name__ == "__main__":
    unittest.main()
