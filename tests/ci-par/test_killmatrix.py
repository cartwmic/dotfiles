"""Tests for tests/support/killmatrix.py, the kill table for any suite: run on a toy repo with a two-test suite and three mutants, as the
tool runs on the macOS runner. The toy repo holds a copy of the tool, so the copy-per-mutant and the child run are the real ones.
Run: python3 tests/ci-par/test_killmatrix.py -v"""
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

TOOL = Path(__file__).resolve().parents[2] / "tests/support/killmatrix.py"


class KillMatrixTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "repo"
        (self.root / "tests/support").mkdir(parents=True)
        (self.root / "tests/support/killmatrix.py").write_text(TOOL.read_text())
        (self.root / "lib.txt").write_text("alpha\nbeta\n")
        suite = self.root / "tests/toy"
        suite.mkdir()
        (suite / "test_toy.py").write_text(textwrap.dedent("""\
            import unittest
            from pathlib import Path
            LIB = Path(__file__).resolve().parents[2] / "lib.txt"
            class A(unittest.TestCase):
                def test_alpha(self):
                    self.assertIn("alpha", LIB.read_text())
            class B(unittest.TestCase):
                def test_beta(self):
                    self.assertIn("beta", LIB.read_text())
                def test_kept(self):
                    self.assertIn("beta", LIB.read_text())
            """))
        (suite / "mutate.py").write_text(textwrap.dedent("""\
            MUTATIONS = [
                ("alpha gone", "alpha", "gamma", "lib.txt"),
                ("beta gone", "beta", "delta", "lib.txt"),
                ("nothing", "zeta", "eta", "lib.txt"),
            ]
            """))
        self.state = Path(self.tmp.name) / "state"

    def tearDown(self):
        self.tmp.cleanup()

    def run_tool(self, *extra):
        out = Path(self.tmp.name) / "out.json"
        r = subprocess.run([sys.executable, str(self.root / "tests/support/killmatrix.py"), "tests/toy", str(out), *extra],
                           cwd=self.root, capture_output=True, text=True, timeout=120,
                           env=dict(os.environ, XDG_STATE_HOME=str(self.state), MUTATE_JOBS="2"))
        return r, (json.loads(out.read_text()) if out.exists() else None)

    def test_each_mutant_lists_every_test_that_kills_it(self):
        r, table = self.run_tool()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)  # the mutant that does not apply is an error
        self.assertEqual(table["kills"]["alpha gone"], ["test_toy.A.test_alpha"])
        self.assertEqual(table["kills"]["beta gone"], ["test_toy.B.test_beta", "test_toy.B.test_kept"])
        self.assertEqual(table["errors"], {"nothing": "pattern found 0 times in lib.txt"})
        self.assertEqual(sorted(table["cost"]), ["test_toy.A.test_alpha", "test_toy.B.test_beta", "test_toy.B.test_kept"])
        self.assertIn("selection: 3 tests matching test*.py in tests/toy; 0 left out whose id contains one of: (nothing)", r.stdout)
        self.assertEqual((self.root / "lib.txt").read_text(), "alpha\nbeta\n", "the repo itself is never edited")

    def test_skipped_tests_are_named_left_out_and_logged(self):
        r, table = self.run_tool("--skip", "test_kept")
        self.assertIn("selection: 3 tests matching test*.py in tests/toy; 1 left out whose id contains one of: test_kept", r.stdout)
        self.assertEqual(table["kills"]["beta gone"], ["test_toy.B.test_beta"])
        self.assertEqual(table["skip"], ["test_kept"])
        rec = json.loads((self.state / "dotfiles-mutate/runs.jsonl").read_text().splitlines()[-1])
        self.assertEqual((rec["tool"], rec["tests"], rec["skipped"], rec["killed"]), ("killmatrix", 2, 1, ["alpha gone", "beta gone"]))
        self.assertEqual(rec["errors"], {"nothing": "pattern found 0 times in lib.txt"})
        self.assertEqual(rec["edited_files"], 0)  # the toy repo is not a git checkout: nothing to count, and no error

    def test_a_mutant_that_hangs_is_an_error_not_a_lost_run(self):
        (self.root / "tests/toy/test_toy.py").write_text((self.root / "tests/toy/test_toy.py").read_text().replace(
            "    def test_alpha(self):\n", "    def test_alpha(self):\n        import time\n        if 'alpha' not in LIB.read_text():\n            time.sleep(30)\n"))
        out = Path(self.tmp.name) / "out.json"
        r = subprocess.run([sys.executable, str(self.root / "tests/support/killmatrix.py"), "tests/toy", str(out)], cwd=self.root,
                           capture_output=True, text=True, timeout=120,
                           env=dict(os.environ, XDG_STATE_HOME=str(self.state), MUTATE_TIMEOUT="5"))
        table = json.loads(out.read_text())
        self.assertEqual(table["errors"]["alpha gone"], "timed out after 5 s", r.stdout + r.stderr)
        self.assertEqual(table["kills"]["beta gone"], ["test_toy.B.test_beta", "test_toy.B.test_kept"])


if __name__ == "__main__":
    unittest.main()
