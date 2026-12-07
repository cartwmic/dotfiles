"""sample-select.sh holds no default roots: SAMPLE_ROOTS and SAMPLE_REQUIRED must be set (mac_backup.py always passes both), and set, it picks files
that exist with the snapshot's size. Run: python3 -m unittest discover -s tests/mac-backup
"""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "dot_local/share/mac-backup/executable_sample-select.sh"


class SampleSelectTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mb-sample-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.nfs = self.tmp / "nfs"
        (self.nfs / "r1").mkdir(parents=True)
        lines = []
        for i in range(3):
            (self.nfs / "r1" / ("f%d" % i)).write_text("x" * 10)
            lines.append('-rw-r--r-- u g 10 2026-01-01 00:00:00 "r1/f%d"' % i)
        self.listing = self.tmp / "listing"
        self.listing.write_text("\n".join(lines) + "\n")

    def run_script(self, **env):
        base = {k: v for k, v in os.environ.items() if not k.startswith("SAMPLE_")}
        return subprocess.run(["sh", str(SCRIPT), str(self.listing), str(self.nfs), "4102444800"], env={**base, **env}, capture_output=True, text=True, timeout=60)

    def test_unset_roots_exit_non_zero_naming_the_variable(self):
        r = self.run_script(SAMPLE_REQUIRED="r1")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("SAMPLE_ROOTS", r.stderr)
        r = self.run_script(SAMPLE_ROOTS="r1")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("SAMPLE_REQUIRED", r.stderr)

    def test_set_roots_print_a_selection(self):
        r = self.run_script(SAMPLE_ROOTS="r1", SAMPLE_REQUIRED="r1", SAMPLE_MIN_FILES="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        rows = [l.split("\t") for l in r.stdout.splitlines()]
        self.assertGreaterEqual(len(rows), 1)
        self.assertTrue(all(row[0] == "10" and row[2].startswith("r1/") for row in rows), rows)


if __name__ == "__main__":
    unittest.main()
