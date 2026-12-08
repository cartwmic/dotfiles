import subprocess
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SAMPLE = """python3           S     runner   __         0.02 secs Tue Dec  8 14:00
python3                 runner   __         0.04 secs Tue Dec  8 14:00
chezmoi           F     runner   __         0.20 secs Tue Dec  8 14:00
git                     runner   __         0.00 secs Tue Dec  8 14:00
not a line
"""


class AcctSummary(unittest.TestCase):
    def run_it(self, text, *args):
        return subprocess.run([sys.executable, str(REPO / "scripts/ci-acct-summary.py"), *args], input=text, capture_output=True, text=True, check=True).stdout

    def test_counts_every_start_and_adds_the_cpu_by_command(self):
        out = self.run_it(SAMPLE)
        self.assertIn("| python3 | 2 | 0.06 |", out)
        self.assertIn("| chezmoi | 1 | 0.20 |", out)
        self.assertIn("| git | 1 | 0.00 |", out)
        self.assertIn("(all 3 commands) | 4 | 0.26 |", out)

    def test_the_biggest_cpu_comes_first_and_top_cuts_the_list(self):
        out = self.run_it(SAMPLE, "--top", "1")
        rows = [l for l in out.splitlines() if l.startswith("| ") and "---" not in l and "command" not in l]
        self.assertTrue(rows[0].startswith("| chezmoi"))
        self.assertNotIn("| git |", out)

    def test_empty_input_prints_an_empty_table_not_a_crash(self):
        self.assertIn("(all 0 commands)", self.run_it(""))


if __name__ == "__main__":
    unittest.main()
