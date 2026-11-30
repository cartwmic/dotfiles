"""scripts/test-changed: it picks the suites a change can affect, runs them, and says what nothing covers."""
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PASS = "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n"
FAIL = "import unittest\nclass T(unittest.TestCase):\n    def test_bad(self):\n        self.fail('marker-from-bad')\n"
RUNNER = "#!/bin/sh\npython3 scripts/ci-par.py \\\n  tests/alpha \\\n  tests/beta \\\n  tests/support \\\n  --per-test tests/heavy \\\n  'tools/gamma:test_*.py' || status=1\n"


class TestChanged(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name in ("test-changed", "check-untested-hunks.py", "commit_range.py", "ci-par.py"):
            (self.root / "scripts").mkdir(exist_ok=True)
            shutil.copy(REPO / "scripts" / name, self.root / "scripts" / name)
        (self.root / "scripts/ci-linux.sh").write_text(RUNNER)
        files = {
            "dot_local/bin/executable_alpha-tool": "#!/usr/bin/env python3\nprint(1)\n",
            "dot_local/bin/executable_orphan": "#!/bin/sh\n:\n",
            "tests/support/helper_lib.py": "X = 1\n",
            "tests/alpha/test_alpha.py": PASS + "# covers executable_alpha-tool\n",
            "tests/beta/test_beta.py": PASS + "import helper_lib\n",
            "tests/heavy/test_heavy.py": PASS,
            "tools/gamma/test_gamma.py": PASS,
        }
        for name, text in files.items():
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text(text)
        for cmd in (["init", "-q", "-b", "main"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "seed"]):
            subprocess.run(["git", *cmd], cwd=self.root, check=True, capture_output=True)

    def run_it(self, *args):
        return subprocess.run([sys.executable, "scripts/test-changed", *args], cwd=self.root, capture_output=True, text=True, timeout=120)

    def test_a_changed_script_selects_only_the_suite_whose_test_names_it(self):
        (self.root / "dot_local/bin/executable_alpha-tool").write_text("#!/usr/bin/env python3\nprint(2)\n")
        r = self.run_it("--list", "main")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("tests/alpha", r.stdout)
        self.assertNotIn("tests/beta", r.stdout)
        self.assertIn("1 suite(s) selected", r.stdout)

    def test_a_changed_file_in_a_suite_folder_selects_that_suite_and_the_suites_that_import_it(self):
        (self.root / "tests/support/helper_lib.py").write_text("X = 2\n")
        r = self.run_it("--list", "main")
        self.assertIn("tests/support", r.stdout)
        self.assertIn("tests/beta", r.stdout)
        self.assertNotIn("tests/alpha", r.stdout)

    def test_a_new_untracked_file_counts_and_a_file_nothing_names_is_printed_not_dropped(self):
        (self.root / "dot_local/bin/executable_orphan").write_text("#!/bin/sh\necho changed\n")
        r = self.run_it("--list", "main")
        self.assertIn("no suite holds or names it: dot_local/bin/executable_orphan", r.stdout)
        self.assertIn("0 suite(s) selected", r.stdout)

    def test_a_passing_selection_exits_0_and_a_failing_one_exits_1_with_the_failure_printed(self):
        (self.root / "tests/alpha/test_alpha.py").write_text(PASS + "# edited\n")
        ok = self.run_it("main")
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        (self.root / "tests/beta/test_beta.py").write_text(FAIL)
        bad = self.run_it("main")
        self.assertEqual(bad.returncode, 1, bad.stdout + bad.stderr)
        self.assertIn("marker-from-bad", bad.stdout + bad.stderr)

    def test_a_pattern_suite_and_a_per_test_suite_run_with_their_ci_arguments(self):
        (self.root / "tools/gamma/test_gamma.py").write_text(PASS + "# edited\n")
        (self.root / "tests/heavy/test_heavy.py").write_text(PASS + "# edited\n")
        r = self.run_it("main")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("tools/gamma", r.stdout)
        self.assertIn("tests/heavy", r.stdout)

    def test_the_real_ci_runner_lists_suites_this_script_can_read(self):
        from importlib.machinery import SourceFileLoader
        from importlib.util import module_from_spec, spec_from_loader
        loader = SourceFileLoader("test_changed", str(REPO / "scripts/test-changed"))
        mod = module_from_spec(spec_from_loader("test_changed", loader))
        loader.exec_module(mod)
        suites = mod.ci_suites((REPO / "scripts/ci-linux.sh").read_text())
        self.assertIn("tests/leak-guard", suites)
        self.assertEqual(suites["tests/heavy-gate"], "--per-test tests/heavy-gate")
        self.assertEqual(suites["dot_local/share/session-recap"], "dot_local/share/session-recap:test_*.py")


if __name__ == "__main__":
    unittest.main()
