"""Run the standing decision rules against disposable inputs and pinned Git examples."""
import subprocess
import unittest
from pathlib import Path


class StandingApprovalJourneyTests(unittest.TestCase):
    def test_00_pure_module_suite(self) -> None:
        res = subprocess.run(
            ["node", "--experimental-strip-types", str(Path(__file__).with_name("test_standing_pure.ts"))],
            capture_output=True, text=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)


if __name__ == "__main__":
    unittest.main()
