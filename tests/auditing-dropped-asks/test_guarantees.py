"""SKILL.md carries the ten guarantees the owner required, each in a row that names the script or reference that carries it, and every one exists.

Run: python3 -m unittest discover -s tests/auditing-dropped-asks -p 'test_guarantees.py'
"""
import support  # first: keeps the run out of the real log
import re
import unittest


class GuaranteesTest(unittest.TestCase):
    def test_ten_guarantee_rows_each_name_an_existing_script_or_reference(self):
        md = (support.SKILL / "SKILL.md").read_text()
        table = md.split("## What the owner required", 1)[1].split("\n## ", 1)[0]
        rows = [l for l in table.splitlines() if l.startswith("|") and not l.startswith("| Guarantee") and not l.startswith("|---")]
        self.assertEqual(len(rows), 10)
        for row in rows:
            targets = re.findall(r"\]\(([^)]+)\)", row.split("|")[2])
            self.assertTrue(targets, row)
            for t in targets:
                self.assertTrue((support.SKILL / t).is_file(), (row, t))


if __name__ == "__main__":
    unittest.main()
