"""The selection reaches the runner (scripts/ci-par.py) and the workflow, and a selector failure never turns a required check off."""
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
RUNNER = REPO / "scripts" / "ci-par.py"
WORKFLOW = (REPO / ".github" / "workflows" / "ci.yml").read_text()

PASS = "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n"
FAIL = "import unittest\nclass T(unittest.TestCase):\n    def test_bad(self):\n        self.fail('marker-ran')\n"


class RunnerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        for name, body in (("good", PASS), ("bad", FAIL)):
            (self.root / name).mkdir()
            (self.root / name / "test_x.py").write_text(body)

    def tearDown(self):
        self.tmp.cleanup()

    def par(self, selection):
        env = {"PATH": "/usr/bin:/bin", "CI_PAR_ONLY": str(self.root / "selection.txt")}
        if selection is not None:
            (self.root / "selection.txt").write_text(selection)
        r = subprocess.run([sys.executable, str(RUNNER), "good", "bad"], cwd=self.root, capture_output=True, text=True, env=env, timeout=120)
        return r.returncode, r.stdout

    def test_a_suite_the_selection_does_not_name_is_not_run(self):
        rc, out = self.par("good\n")
        self.assertEqual(rc, 0, out)
        self.assertIn("1 of 2 not selected", out)

    def test_the_whole_suite_runs_for_a_star_and_for_a_selection_that_cannot_be_read(self):
        for name, selection in {"a star": "*\n", "a missing file": None}.items():
            with self.subTest(name):
                rc, out = self.par(selection)
                self.assertEqual(rc, 1, out)
                self.assertIn("marker-ran", out)


class WorkflowTest(unittest.TestCase):
    def job(self, name):
        return re.search(r"^  " + name + r":\n(.*?)(?=^  \S|\Z)", WORKFLOW, re.S | re.M).group(1)

    def test_the_macos_job_is_skipped_only_when_the_scope_job_succeeded_and_said_skip(self):
        cond = re.search(r"^    if: (.*)$", self.job("mise-tests"), re.M).group(1)
        self.assertEqual(cond, "${{ always() && (needs.scope.result != 'success' || needs.scope.outputs.macos != 'skip') }}")

    def test_a_pull_request_job_checks_out_the_head_the_gate_reads_the_tree_of(self):
        for name in ("tests", "release-pins", "scope", "mise-tests"):
            with self.subTest(name):
                self.assertIn("ref: ${{ github.event.pull_request.head.sha || github.sha }}", self.job(name))

    def test_only_a_pull_request_scopes_the_linux_suites(self):
        self.assertIn("CI_SCOPE_BASE: ${{ github.event.pull_request.base.sha }}", self.job("tests"))


if __name__ == "__main__":
    unittest.main()
