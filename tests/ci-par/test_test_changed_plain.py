"""scripts/test-changed --plain and --commands: the list mode the change workflow reads. Plain mode prints one suite folder per line and refuses (exit 2,
empty stdout, one `refused:` line) whenever it cannot answer with a few suites. --commands prints `folder<TAB>command` lines (scripts/ci-suite), one per
ci-par argument group ci-linux.sh gives the folder. Both run against a small fixture repo, except the --commands check on agent-alert, which runs on this repo."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CI_LINUX = """#!/bin/sh
set -eu
python3 scripts/ci-par.py \\
  tests/alpha \\
  tests/t3-workflows \\
  --per-test tests/heavy \\
  'dot_local/x/tests:test_*.py' \\
  tests/agent-desktop \\
  tests/beta || status=1
python3 scripts/ci-par.py --shards 2 tests/kgate
"""
PASS = "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n"


def git(root, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=root, check=True, capture_output=True)


def run(root, *args):
    env = dict(os.environ, XDG_STATE_HOME=str(root.parent / "state"))   # outside the fixture repo: the run log is not a change
    return subprocess.run(["python3", str(root / "scripts/test-changed"), *args], cwd=root, capture_output=True, text=True, env=env)


class PlainFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        root = Path(cls.tmp.name) / "repo"
        (root / "scripts").mkdir(parents=True)
        for name in ("test-changed", "check-untested-hunks.py", "commit_range.py"):
            shutil.copy(REPO / "scripts" / name, root / "scripts" / name)
        (root / "scripts/ci-linux.sh").write_text(CI_LINUX)
        (root / "scripts/test-changed-seconds.txt").write_text("tests/beta 99\ntests/t3-workflows 99\n")
        files = {
            "tests/alpha/test_alpha.py": PASS, "tests/alpha/data.txt": "a\n",
            "tests/heavy/test_heavy.py": PASS,
            "tests/beta/test_beta.py": PASS,
            "tests/t3-workflows/test_t3.py": PASS + "# reads dot_t3/workflows/change.ts\n",
            "dot_t3/workflows/change.ts": "export {};\n",
            "tests/agent-desktop/test_ad.py": PASS,
            "tests/kgate/test_k.py": PASS,
            "tests/support/shared_lib.py": "X = 1\n",
            "dot_local/x/tests/test_a.py": PASS, "dot_local/x/tests/test_b.py": PASS,
        }
        for name, text in files.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text)
        git(root, "init", "-q", "-b", "main")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "base")
        git(root, "tag", "base")
        cls.root = root

    def tearDown(self):
        git(self.root, "reset", "-q", "--hard", "base")

    def change(self, path, text=" "):
        """Commit one change on top of the tagged base commit; plain mode runs against the tag `base`."""
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "change " + path)

    def plain(self, *extra):
        return run(self.root, "--plain", *extra, "base")


class TestPlain(PlainFixture):
    def test_one_suite_prints_only_that_folder(self):
        self.change("tests/alpha/data.txt", "b\n")
        got = self.plain()
        self.assertEqual((got.returncode, got.stdout), (0, "tests/alpha\n"), got.stderr)

    def test_shared_file_refuses_with_empty_stdout(self):
        self.change("tests/support/shared_lib.py", "X = 2\n")
        got = self.plain()
        self.assertEqual((got.returncode, got.stdout), (2, ""), got.stderr)
        self.assertEqual(got.stderr.splitlines()[0], "refused: shared tests/support/shared_lib.py")

    def test_unmapped_file_refuses(self):
        self.change("zz/unknown.bin", "bytes\n")
        got = self.plain()
        self.assertEqual((got.returncode, got.stdout), (2, ""), got.stderr)
        self.assertEqual(got.stderr.splitlines()[0], "refused: unmapped zz/unknown.bin")

    def test_no_change_refuses_as_empty(self):
        git(self.root, "commit", "-q", "--allow-empty", "-m", "nothing")
        got = self.plain()
        self.assertEqual((got.returncode, got.stdout), (2, ""), got.stderr)
        self.assertEqual(got.stderr.splitlines()[0], "refused: empty")

    def test_docs_plan_beside_a_suite_change_selects_the_suite(self):
        for path, text in (("tests/alpha/data.txt", "b\n"), ("docs/plans/x.md", "plan\n")):
            (self.root / path).parent.mkdir(parents=True, exist_ok=True)
            (self.root / path).write_text(text)
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "mixed")
        got = self.plain()
        self.assertEqual((got.returncode, got.stdout), (0, "tests/alpha\n"), got.stderr)

    def test_docs_only_change_refuses_empty(self):
        self.change("docs/plans/x.md", "plan\n")
        got = self.plain()
        self.assertEqual((got.returncode, got.stdout), (2, ""), got.stderr)
        self.assertEqual(got.stderr.splitlines()[0], "refused: empty")

    def test_other_docs_file_still_refuses_unmapped(self):
        self.change("docs/other.md", "x\n")
        got = self.plain()
        self.assertEqual((got.returncode, got.stdout), (2, ""), got.stderr)
        self.assertEqual(got.stderr.splitlines()[0], "refused: unmapped docs/other.md")

    def test_a_readme_lookalike_beside_a_suite_edit_refuses_unmapped(self):
        # A prefix match would let a backup of the README beside a suite edit skip the full check. The lookalike's name is built from parts:
        # written out, any test that names it would count as its reader, and the selector would select suites for it instead of refusing.
        lookalike = "tests/" + "README" + ".md" + ".bak"
        self.change("tests/alpha/data.txt", "d\n")
        self.change(lookalike, "x\n")
        got = self.plain()
        self.assertEqual((got.returncode, got.stdout), (2, ""), got.stderr)
        self.assertEqual(got.stderr.splitlines()[0], "refused: unmapped " + lookalike)

    def test_no_test_in_this_repo_writes_the_readme_lookalike_out(self):
        # The selector counts any suite file whose text holds a changed file's name as that file's reader. A test that wrote the lookalike
        # out would be its reader, and editing a README backup would select suites instead of refusing as unmapped.
        lookalike = "tests/" + "README" + ".md" + ".bak"
        hits = [str(p.relative_to(REPO)) for p in (REPO / "tests").rglob("*") if p.is_file() and "__pycache__" not in p.parts
                and lookalike in p.read_text(errors="ignore")]
        self.assertEqual(hits, [])

    def test_the_exact_readme_beside_a_suite_edit_selects_the_suite(self):
        self.change("tests/alpha/data.txt", "e\n")
        self.change("tests/README.md", "x\n")
        got = self.plain()
        self.assertEqual((got.returncode, got.stdout), (0, "tests/alpha\n"), got.stderr)

    def test_agent_desktop_is_full_setup_only(self):
        self.change("tests/agent-desktop/test_ad.py", "# edit\n")
        got = self.plain()
        self.assertEqual((got.returncode, got.stdout), (2, ""), got.stderr)
        self.assertEqual(got.stderr.splitlines()[0], "refused: only-full tests/agent-desktop")

    def test_slow_suite_is_named_and_absent(self):
        self.change("tests/beta/test_beta.py", PASS + "# edit\n")
        self.change("tests/alpha/data.txt", "c\n")
        got = self.plain()
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertEqual(got.stdout, "tests/alpha\n")
        self.assertIn("slow-skipped: tests/beta (99 s)", got.stderr)

    def test_slow_suite_alone_is_kept(self):
        self.change("tests/beta/test_beta.py", PASS + "# edit\n")
        got = self.plain()
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertEqual(got.stdout, "tests/beta\n")
        self.assertIn("slow-kept: tests/beta", got.stderr)

    def test_slow_flag_includes_it(self):
        self.change("tests/beta/test_beta.py", PASS + "# edit\n")
        self.change("tests/alpha/data.txt", "d\n")
        got = self.plain("--slow")
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertEqual(got.stdout, "tests/alpha\ntests/beta\n")

    def test_t3_workflows_is_not_slow_skipped_when_a_workflow_file_changes(self):
        self.change("dot_t3/workflows/change.ts", "export const x = 1;\n")
        self.change("tests/alpha/data.txt", "e\n")
        got = self.plain()
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertEqual(got.stdout, "tests/alpha\ntests/t3-workflows\n")
        self.assertNotIn("slow-skipped: tests/t3-workflows", got.stderr)

    def test_slow_t3_workflows_is_skipped_when_no_workflow_file_changes(self):
        self.change("tests/t3-workflows/test_t3.py", PASS + "# edit\n")
        self.change("tests/alpha/data.txt", "f\n")
        got = self.plain()
        self.assertEqual(got.stdout, "tests/alpha\n")
        self.assertIn("slow-skipped: tests/t3-workflows (99 s)", got.stderr)

    def test_unmeasured_is_listed_and_named(self):
        self.change("tests/heavy/test_heavy.py", PASS + "# edit\n")
        got = self.plain()
        self.assertEqual(got.stdout, "tests/heavy\n")
        self.assertIn("unmeasured: tests/heavy", got.stderr)


class TestCommands(unittest.TestCase):
    def commands(self, *folders):
        return subprocess.run(["python3", str(REPO / "scripts/test-changed"), "--commands", *folders], cwd=REPO, capture_output=True, text=True)

    def test_agent_alert_gets_every_ci_par_argument_in_order(self):
        got = self.commands("dot_local/share/agent-alert/tests")
        self.assertEqual(got.returncode, 0, got.stderr)
        lines = got.stdout.splitlines()
        self.assertEqual(len(lines), 5, got.stdout)
        for line in lines:
            folder, command = line.split("\t")
            self.assertEqual(folder, "dot_local/share/agent-alert/tests")
            self.assertTrue(command.startswith("scripts/ci-suite "), command)
        self.assertEqual([line.split("\t")[1].rsplit(":", 1)[1] for line in lines],
                         ["test_doorbell.py", "test_core.py", "test_docs.py", "test_packaging.py", "test_packaging_noadapters.py"])

    def test_glob_argument_is_quoted(self):
        got = self.commands("dot_local/share/session-recap")
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertIn("'dot_local/share/session-recap:test_*.py'", got.stdout)
        self.assertTrue(got.stdout.startswith("dot_local/share/session-recap\tscripts/ci-suite "), got.stdout)

    def test_full_setup_folder_refused(self):
        got = self.commands("tests/agent-desktop")
        self.assertEqual((got.returncode, got.stdout), (2, ""))
        self.assertEqual(got.stderr.strip(), "refused: only-full tests/agent-desktop")

    def test_a_pool_folder_with_no_group_is_refused_not_printed_empty(self):
        from importlib.machinery import SourceFileLoader
        import importlib.util
        spec = importlib.util.spec_from_loader("test_changed_mod", SourceFileLoader("test_changed_mod", str(REPO / "scripts/test-changed")))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.ci_par_groups = lambda text: []   # the second parser drifts and finds no groups
        import contextlib
        import io
        err, out = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            code = mod.commands_mode(["dot_local/share/session-recap"])
        self.assertEqual((code, out.getvalue()), (2, ""))
        self.assertEqual(err.getvalue().strip(), "refused: no-group dot_local/share/session-recap")

    def test_the_two_parsers_agree_on_this_repos_pool(self):
        from importlib.machinery import SourceFileLoader
        import importlib.util
        spec = importlib.util.spec_from_loader("test_changed_mod2", SourceFileLoader("test_changed_mod2", str(REPO / "scripts/test-changed")))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        text = (REPO / "scripts/ci-linux.sh").read_text()
        suites, _ = mod.ci_commands(text)
        self.assertEqual({name for name, _ in mod.ci_par_groups(text)}, set(suites))

    def test_non_pool_folder_refused(self):
        got = self.commands("tests/kgate")
        self.assertEqual((got.returncode, got.stdout), (2, ""))
        self.assertTrue(got.stderr.startswith("refused: not-pool tests/kgate"), got.stderr)


if __name__ == "__main__":
    unittest.main()
