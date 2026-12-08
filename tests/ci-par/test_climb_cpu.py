"""scripts/climb-cpu.py: a CPU cut counts only when the suite's ids and outcomes are the ones recorded before the climb."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "climb-cpu.py"
TWO = "import unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n        pass\n    def test_b(self):\n        pass\n"


def climb(root, *args):
    r = subprocess.run([sys.executable, str(SCRIPT), "suite", "--root", str(root), "--runs", "2", *args], capture_output=True, text=True, timeout=120)
    return r.returncode, r.stdout + r.stderr


class ClimbCpuTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "suite").mkdir()
        self.test_file = self.root / "suite" / "test_x.py"
        self.test_file.write_text(TWO)
        self.record = self.root / "record.json"

    def record_it(self):
        rc, out = climb(self.root, "--record", str(self.record))
        self.assertEqual(rc, 0, out)
        return out

    def test_record_then_check_prints_the_score_as_its_last_line(self):
        self.record_it()
        rc, out = climb(self.root, "--check", str(self.record))
        self.assertEqual(rc, 0, out)
        self.assertIn("ids and outcomes equal the record (2 ids)", out)
        last = out.strip().splitlines()[-1]
        self.assertRegex(last, r"^score: \d+\.\d\d$")

    def test_a_deleted_test_is_not_a_gain(self):
        self.record_it()
        self.test_file.write_text("import unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n        pass\n")
        rc, out = climb(self.root, "--check", str(self.record))
        self.assertEqual(rc, 1)
        self.assertIn("CLIMB: id lost:", out)
        self.assertIn("test_b", out)

    def test_a_test_turned_into_a_skip_is_not_a_gain(self):
        self.record_it()
        self.test_file.write_text(TWO.replace("    def test_b", "    @unittest.skip('later')\n    def test_b"))
        rc, out = climb(self.root, "--check", str(self.record))
        self.assertEqual(rc, 1)
        self.assertIn("outcome changed ok -> skipped", out)

    def test_an_added_test_and_a_failing_run_both_fail(self):
        self.record_it()
        self.test_file.write_text(TWO + "    def test_c(self):\n        pass\n")
        rc, out = climb(self.root, "--check", str(self.record))
        self.assertEqual((rc, "id added" in out), (1, True), out)
        self.test_file.write_text(TWO + "    def test_c(self):\n        self.fail('boom')\n")
        rc, out = climb(self.root, "--check", str(self.record))
        self.assertEqual(rc, 1)
        self.assertIn("the suite must pass", out)

    def test_a_missing_record_or_suite_is_misuse_not_a_pass(self):
        self.assertEqual(climb(self.root, "--check", str(self.root / "nope.json"))[0], 2)
        r = subprocess.run([sys.executable, str(SCRIPT), "gone", "--root", str(self.root), "--record", str(self.record)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)


if __name__ == "__main__":
    unittest.main()
