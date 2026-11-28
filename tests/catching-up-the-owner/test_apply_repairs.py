"""apply_repairs.py on a made-up page: exact repairs apply, anything else leaves the page as it was.

Run: python3 -m unittest discover -s tests/catching-up-the-owner -p 'test_apply_repairs.py'
"""
import support  # first: keeps the run out of the real logs
import json
import unittest

PAGE = "The export runs first.\nThe report runs second.\nThe report is short.\n"
# name, repairs by file, expected exit, expected page
CASES = [
    ("applied in order, across files", [[{"old": "export runs first", "new": "export now runs first"}], [{"old": "second", "new": "last"}]], 0,
     "The export now runs first.\nThe report runs last.\nThe report is short.\n"),
    ("the old words are not found", [[{"old": "export runs third", "new": "x"}, {"old": "second", "new": "last"}]], 1, PAGE),
    ("the old words are found twice", [[{"old": "The report", "new": "A report"}]], 1, PAGE),
    ("a later repair whose old words an earlier one removed", [[{"old": "runs second", "new": "ends"}], [{"old": "runs second", "new": "stops"}]], 1, PAGE),
]


class ApplyRepairsTest(unittest.TestCase):
    def test_applies_exact_repairs_and_changes_nothing_when_one_does_not_match_exactly_once(self):
        for name, files, code, expected in CASES:
            with self.subTest(name):
                work = support.scratch_dir()
                (work / "page.md").write_text(PAGE)
                paths = []
                for n, repairs in enumerate(files):
                    (work / f"r{n}.json").write_text(json.dumps(repairs))
                    paths.append(work / f"r{n}.json")
                r = support.run("apply_repairs.py", work / "page.md", *paths)
                self.assertEqual(r.returncode, code, r.stdout)
                self.assertEqual((work / "page.md").read_text(), expected)
                self.assertEqual(r.stdout.count("FAIL"), 0 if code == 0 else 1)


if __name__ == "__main__":
    unittest.main()
