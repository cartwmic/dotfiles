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
RUNNER = "#!/bin/sh\npython3 scripts/ci-par.py \\\n  tests/alpha \\\n  tests/beta \\\n  tests/libs \\\n  tests/support \\\n  --per-test tests/heavy \\\n  'tools/gamma:test_*.py' || status=1\n"


class TestChanged(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name in ("test-changed", "check-untested-hunks.py", "commit_range.py", "ci-par.py"):
            (self.root / "scripts").mkdir(exist_ok=True)
            shutil.copy(REPO / "scripts" / name, self.root / "scripts" / name)
        (self.root / "scripts/ci-linux.sh").write_text(RUNNER)
        (self.root / "scripts/test-changed-seconds.txt").write_text("# comment\ntests/slowpoke 90\ntests/alpha 5\n")
        files = {
            "dot_local/bin/executable_alpha-tool": "#!/usr/bin/env python3\nprint(1)\n",
            "dot_local/bin/executable_orphan": "#!/bin/sh\n:\n",
            "tests/support/shared_lib.py": "X = 1\n",
            "tests/libs/helper_lib.py": "X = 1\n",
            "tests/libs/test_libs.py": PASS,
            "docs/notes.md": "words\n",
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
        (self.root / "tests/libs/helper_lib.py").write_text("X = 2\n")
        r = self.run_it("--list", "main")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("tests/libs", r.stdout)
        self.assertIn("tests/beta", r.stdout)
        self.assertNotIn("tests/alpha", r.stdout)

    def test_a_shared_file_is_refused_not_answered_with_a_few_suites_and_the_full_command_is_named(self):
        for name in ("tests/support/shared_lib.py", "scripts/ci-linux.sh", "scripts/test-changed", ".github/workflows/ci.yml", ".chezmoiignore"):
            with self.subTest(name):
                self.setUp() if name != "tests/support/shared_lib.py" else None
                path = self.root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(path.read_text() + "\n# edit\n" if path.exists() else "x\n")
                for args in (("--list", "main"), ("main",)):
                    r = self.run_it(*args)
                    self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                    self.assertIn("shared file changed: " + name, r.stdout)
                    self.assertIn("REFUSED", r.stdout)
                    self.assertIn("Run the whole check: scripts/ci-linux.sh", r.stdout)
                    self.assertNotIn("suite(s) selected", r.stdout)

    def test_a_script_no_suite_holds_or_names_is_refused_and_a_document_is_only_printed(self):
        (self.root / "dot_local/bin/executable_orphan").write_text("#!/bin/sh\necho changed\n")
        r = self.run_it("main")
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("no suite holds or names it: dot_local/bin/executable_orphan", r.stdout)
        self.assertIn("Run the whole check: scripts/ci-linux.sh", r.stdout)
        subprocess.run(["git", "checkout", "-q", "--", "."], cwd=self.root, check=True)
        (self.root / "docs/notes.md").write_text("more words\n")
        d = self.run_it("main")
        self.assertEqual(d.returncode, 0, d.stdout)
        self.assertIn("no suite holds or names it (a document): docs/notes.md", d.stdout)
        self.assertIn("0 suite(s) selected", d.stdout)

    def test_a_new_untracked_file_counts(self):
        (self.root / "tests/alpha/test_new.py").write_text(PASS)
        r = self.run_it("--list", "main")
        self.assertIn("tests/alpha", r.stdout)
        self.assertIn("tests/alpha/test_new.py", r.stdout)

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

    def test_a_selected_suite_over_the_limit_is_skipped_and_named_and_slow_runs_it(self):
        (self.root / "tests/slowpoke").mkdir()
        (self.root / "tests/slowpoke/test_slow.py").write_text(FAIL)
        (self.root / "scripts/ci-linux.sh").write_text(RUNNER.replace("tests/beta", "tests/beta \\\n  tests/slowpoke"))
        subprocess.run(["git", "add", "-A"], cwd=self.root, check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "slowpoke"], cwd=self.root, check=True)
        (self.root / "tests/slowpoke/test_slow.py").write_text(FAIL + "# edited\n")
        skipped = self.run_it("main")
        self.assertEqual(skipped.returncode, 0, skipped.stdout + skipped.stderr)
        self.assertIn("!! NOT RUN, SLOW: tests/slowpoke (90 s)", skipped.stdout)
        self.assertIn("scripts/test-changed --slow", skipped.stdout)
        self.assertIn("1 suite(s) selected, 0 run, 1 skipped as slow", skipped.stdout)
        ran = self.run_it("--slow", "main")
        self.assertEqual(ran.returncode, 1, ran.stdout + ran.stderr)
        self.assertIn("marker-from-bad", ran.stdout + ran.stderr)

    def test_the_skipped_slow_suites_are_a_banner_with_the_slow_command_before_the_run_and_again_as_the_last_lines(self):
        (self.root / "tests/slowpoke").mkdir()
        (self.root / "tests/slowpoke/test_slow.py").write_text(PASS + "# covers executable_alpha-tool\n")
        (self.root / "scripts/ci-linux.sh").write_text(RUNNER.replace("tests/beta", "tests/beta \\\n  tests/slowpoke"))
        subprocess.run(["git", "add", "-A"], cwd=self.root, check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "slowpoke"], cwd=self.root, check=True)
        (self.root / "dot_local/bin/executable_alpha-tool").write_text("#!/usr/bin/env python3\nprint(3)\n")
        r = self.run_it("main")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        banner = "!! NOT RUN, SLOW: tests/slowpoke (90 s)"
        self.assertEqual(r.stdout.count(banner), 2, r.stdout)
        lines = r.stdout.rstrip().splitlines()
        self.assertEqual(lines[-3:], [banner, "!!   run them too:  scripts/test-changed --slow", "!!   the merge check (CI `tests`) runs every suite: scripts/ci-linux.sh"])
        self.assertLess(r.stdout.index(banner), r.stdout.index("tests/alpha:"), "the banner comes before the run as well")

    def test_every_suite_in_the_seconds_file_is_a_suite_the_ci_runner_runs(self):
        from importlib.machinery import SourceFileLoader
        from importlib.util import module_from_spec, spec_from_loader
        loader = SourceFileLoader("test_changed", str(REPO / "scripts/test-changed"))
        mod = module_from_spec(spec_from_loader("test_changed", loader))
        loader.exec_module(mod)
        suites = mod.ci_suites((REPO / "scripts/ci-linux.sh").read_text())
        seconds = mod.suite_seconds((REPO / "scripts/test-changed-seconds.txt").read_text())
        self.assertEqual(sorted(set(seconds) - set(suites)), [])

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
