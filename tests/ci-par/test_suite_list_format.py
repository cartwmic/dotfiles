"""The shared suite-list format: `scripts/test-changed --plain` produces it, and `test-ledger run --suites FILE` reads it. suite-list-check is the checker both
sides use. The dotfiles side is proven here; the test-ledger side runs when test-ledger is on PATH and otherwise prints NOT PROVEN."""
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(HERE))
from test_test_changed_plain import PlainFixture, run  # noqa: E402


def check(text, root=REPO):
    return subprocess.run([sys.executable, str(REPO / "scripts/suite-list-check"), "--root", str(root)], input=text, capture_output=True, text=True)


class TestSuiteListFormat(unittest.TestCase):
    def test_good_fixture_passes(self):
        good = (HERE / "fixtures/suite-list.txt").read_text()
        self.assertEqual(check(good).returncode, 0)

    def test_bad_fixture_is_refused(self):
        bad = (HERE / "fixtures/suite-list-bad.txt").read_text()
        got = check(bad)
        self.assertEqual(got.returncode, 1, got.stderr)
        self.assertIn("line 2: not a suite folder", got.stderr)
        self.assertIn("no such folder", got.stderr)
        for number in (6, 7, 8):   # an absolute path, "..", and a path that climbs out and back in
            self.assertIn("line %d: not a suite folder" % number, got.stderr)

    def test_plain_output_of_a_fixture_repo_passes(self):
        fixture = PlainFixture
        fixture.setUpClass.__func__(fixture)
        try:
            fixture_case = fixture()
            fixture_case.change("tests/alpha/data.txt", "z\n")
            got = run(fixture.root, "--plain", "base")
            self.assertEqual(got.returncode, 0, got.stderr)
            self.assertEqual(check(got.stdout, fixture.root).returncode, 0)
            fixture_case.tearDown()
        finally:
            fixture.tmp.cleanup()

    def test_test_ledger_leg(self):
        """test-ledger reads the list through `test-ledger run --suites FILE`, which starts cluster jobs, so a unit test only checks that the option is
        there and says one folder per line. The reading itself was run live (see the PR body)."""
        if shutil.which("test-ledger") is None:
            print("NOT PROVEN: test-ledger run --suites (Retro lead): test-ledger is not on PATH here", file=sys.stderr)
            return
        out = subprocess.run(["test-ledger", "run", "--help"], capture_output=True, text=True)
        # --help exits 2 here: test-ledger turns the argparse exit into its own usage-error code, but still prints the help.
        self.assertIn("--suites", out.stdout)
        self.assertIn("one suite folder per line", " ".join(out.stdout.split()))


if __name__ == "__main__":
    unittest.main()
