"""runlist.py: the Linux run list, read from scripts/ci-linux.sh's text. Folders only, flags and their values never suites."""
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "dot_local/share/test-ledger"))
import runlist  # noqa: E402


def tree(files):
    """A temp folder holding the given {relative path: text}; folders are made for every file."""
    root = Path(tempfile.mkdtemp(prefix="runlist-"))
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def ci_linux(block):
    return "#!/bin/sh\nstatus=0\n" + block + "\n[ $status -eq 0 ]\n"


class RealRunList(unittest.TestCase):
    def setUp(self):
        self.text = (ROOT / "scripts/ci-linux.sh").read_text(encoding="utf-8")
        self.specs = runlist.linux_suites(self.text, str(ROOT))

    def test_no_flag_or_value_is_a_suite(self):
        folders = [folder for folder, _ in self.specs]
        for bad in ("--shards", "--split", "--hold-file", "--hold", "2", "4", "$kgate_timing"):
            self.assertNotIn(bad, folders)
        self.assertFalse([f for f in folders if f.startswith("-") or "$" in f])

    def test_every_suite_is_a_folder_of_the_tree(self):
        for folder, _ in self.specs:
            self.assertTrue((ROOT / folder).is_dir(), folder)

    def test_the_sharded_and_split_suites_are_there_with_their_folders(self):
        specs = dict(self.specs)
        self.assertIn("tests/kgate", specs)
        self.assertIn("tests/pi-mcp-lazy", specs)
        self.assertEqual(specs["dot_local/share/session-recap"], "test_*.py")


class ParArgparse(unittest.TestCase):
    """Pins runlist.PAR_FLAGS to scripts/ci-par.py's own argparse: a new ci-par flag breaks this test before it breaks a run."""

    def test_the_flag_table_is_ci_pars_argparse(self):
        text = (ROOT / "scripts/ci-par.py").read_text(encoding="utf-8")
        counted = {}
        for m in re.finditer(r'ap\.add_argument\("(--[a-z-]+)"([^)]*)\)', text):
            flag, rest = m.group(1), m.group(2)
            nargs = re.search(r"nargs=(\d+)", rest)
            counted[flag] = int(nargs.group(1)) if nargs else 1
        self.assertEqual(counted, {flag: len(values) for flag, values in runlist.PAR_FLAGS.items()})


class Parsing(unittest.TestCase):
    def test_folder_selects_the_entire_directory(self):
        root = tree({"tests/a/test_x.py": ""})
        text = ci_linux("python3 scripts/ci-par.py --folder tests/a || status=1\n")
        self.assertEqual(runlist.linux_suites(text, str(root)), [("tests/a", "test*.py")])

    def test_a_flag_value_is_skipped_and_the_folder_is_kept(self):
        root = tree({"tests/a/test_x.py": "", "tests/b/test_y.py": ""})
        text = ci_linux("python3 scripts/ci-par.py \\\n  --hold X --split 2 tests/a \\\n  tests/b || status=1\n")
        self.assertEqual(runlist.linux_suites(text, str(root)), [("tests/a", "test*.py"), ("tests/b", "test*.py")])

    def test_a_variable_as_a_hold_file_is_not_a_suite(self):
        root = tree({"tests/a/test_x.py": ""})
        text = ci_linux('python3 scripts/ci-par.py \\\n  --shards 2 tests/a --hold-file "$kgate_timing" || status=1\n')
        self.assertEqual(runlist.linux_suites(text, str(root)), [("tests/a", "test*.py")])

    def test_a_commented_suite_is_not_read(self):
        root = tree({"tests/a/test_x.py": "", "tests/b/test_y.py": ""})
        text = ci_linux("python3 scripts/ci-par.py \\\n  tests/a \\\n  # tests/b \\\n  || status=1\n")
        self.assertEqual(runlist.linux_suites(text, str(root)), [("tests/a", "test*.py")])

    def test_a_discover_line_is_read_with_its_pattern(self):
        root = tree({"tests/a/test_x.py": "", "tests/c/x.py": ""})
        text = ci_linux("python3 scripts/ci-par.py \\\n  tests/a:test_x.py || status=1\npython3 -m unittest discover -s tests/c -p x.py\n")
        self.assertEqual(runlist.linux_suites(text, str(root)), [("tests/a", "test_x.py"), ("tests/c", "x.py")])

    def test_an_unknown_flag_raises(self):
        root = tree({"tests/a/test_x.py": ""})
        with self.assertRaises(runlist.RunListError):
            runlist.linux_suites(ci_linux("python3 scripts/ci-par.py --bogus tests/a || status=1\n"), str(root))

    def test_a_name_that_is_not_a_folder_raises(self):
        root = tree({"tests/a/test_x.py": ""})
        with self.assertRaises(runlist.RunListError):
            runlist.linux_suites(ci_linux("python3 scripts/ci-par.py tests/missing || status=1\n"), str(root))

    def test_a_flag_with_no_value_raises(self):
        root = tree({"tests/a/test_x.py": ""})
        with self.assertRaises(runlist.RunListError):
            runlist.linux_suites(ci_linux("python3 scripts/ci-par.py tests/a --split 2 || status=1\n"), str(root))

    def test_every_ci_par_command_is_read_not_only_the_first(self):
        root = tree({"tests/a/test_x.py": "", "tests/sharded/test_s.py": ""})
        text = ci_linux("python3 scripts/ci-par.py tests/a || status=1\npython3 scripts/ci-par.py --shards 4 tests/sharded --hold-file tests/sharded/held.txt || status=1\n")
        self.assertEqual(runlist.linux_suites(text, str(root)), [("tests/a", "test*.py"), ("tests/sharded", "test*.py")])

    def test_a_ci_par_command_without_status_is_refused(self):
        root = tree({"tests/a/test_x.py": ""})
        text = ci_linux("python3 scripts/ci-par.py tests/a\npython3 scripts/ci-par.py tests/a || status=1\n")
        with self.assertRaises(runlist.RunListError):
            runlist.linux_suites(text, str(root))

    def test_no_ci_par_command_raises(self):
        root = tree({"tests/a/test_x.py": ""})
        with self.assertRaises(runlist.RunListError):
            runlist.linux_suites(ci_linux("echo nothing\n"), str(root))

    def test_a_head_with_a_poisoned_checker_still_gives_the_list(self):
        # The parser never reads or runs a file of the tree it is given: only the text. A head's checker that would exit is not loaded.
        root = tree({"tests/a/test_x.py": "", "scripts/check-ci-coverage.py": "raise SystemExit(99)\n"})
        text = ci_linux("python3 scripts/ci-par.py tests/a || status=1\n")
        self.assertEqual(runlist.linux_suites(text, str(root)), [("tests/a", "test*.py")])


if __name__ == "__main__":
    unittest.main()
