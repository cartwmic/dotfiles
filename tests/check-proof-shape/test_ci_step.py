"""The CI step for check-proof-shape (scripts/ci-proof-shape.sh, dotfiles#1926). No mocks: each case builds a scratch git repo that holds the real
check, commits a head, and runs the real script on the real diff. A PR that edits the check must be judged by main's copy, so a head that guts the
check and adds a mock import is still refused."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "ci-proof-shape.sh"
GIT = ["-c", "user.email=check@example.invalid", "-c", "user.name=check"]
LIBRARY = "dot_local/share/agent-harness/check_proof_shape"
COMMAND = "dot_local/bin/executable_check-proof-shape"
MOCK_TEST = "tests/test_added_mock.py"
MOCK_LINE = "from unittest import mock\n"
CLEAN_TEST = "tests/test_added_pure.py"
CLEAN_LINE = "def test_sum():\n    assert 1 + 1 == 2\n"
# The loosening a PR could make: the check reads every diff and finds nothing to refuse.
GUTED = "\ncheck = lambda repo, base, head: (0, [])\n"


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *GIT, *args], capture_output=True, text=True, check=True).stdout.strip()


def commit(repo, message):
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def write(repo, rel, text, append=False):
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a" if append else "w", encoding="utf-8") as handle:
        handle.write(text)


def run_step(repo, base, head, tmp):
    env = dict(os.environ, XDG_STATE_HOME=str(tmp / "state"), TMPDIR=str(tmp))
    return subprocess.run(["sh", str(SCRIPT), base, head], cwd=repo, capture_output=True, text=True, env=env)


class CiStepTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="ci-proof-shape-"))
        cls.template = cls.tmp / "template"
        cls.template.mkdir()
        git(cls.template, "init", "-q", "-b", "main")
        shutil.copytree(ROOT / LIBRARY, cls.template / LIBRARY, ignore=shutil.ignore_patterns("__pycache__"))
        (cls.template / COMMAND).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / COMMAND, cls.template / COMMAND)
        write(cls.template, "README", "base\n")
        cls.base = commit(cls.template, "base")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def head(self, name, edits):
        repo = self.tmp / name
        shutil.copytree(self.template, repo, symlinks=True)
        for rel, text, append in edits:
            write(repo, rel, text, append)
        return repo, commit(repo, f"head {name}")

    def test_a_pr_that_guts_the_check_is_still_refused_by_mains_copy(self):
        repo, head = self.head("gutted", [(f"{LIBRARY}/cli.py", GUTED, True), (MOCK_TEST, MOCK_LINE, False)])
        proc = run_step(repo, self.base, head, self.tmp)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn(f"{MOCK_TEST}: mock-import", proc.stdout)
        self.assertIn("main's copy", proc.stdout)

    def test_the_same_head_passes_when_its_own_copy_judges_it(self):
        """The hole #1926 closes: the head's own gutted copy accepts the head, so only main's copy stops it."""
        repo, head = self.head("own-copy", [(f"{LIBRARY}/cli.py", GUTED, True), (MOCK_TEST, MOCK_LINE, False)])
        env = dict(os.environ, XDG_STATE_HOME=str(self.tmp / "own-state"))
        proc = subprocess.run(["python3", str(repo / COMMAND), "--base", self.base, "--head", head, str(repo)], capture_output=True, text=True, env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_a_pr_that_does_not_touch_the_check_is_judged_in_place(self):
        repo, head = self.head("plain-mock", [(MOCK_TEST, MOCK_LINE, False)])
        proc = run_step(repo, self.base, head, self.tmp)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn(f"{MOCK_TEST}: mock-import", proc.stdout)
        self.assertNotIn("main's copy", proc.stdout)

    def test_the_temp_copy_is_removed_whatever_the_verdict(self):
        for name, edits in (("rm-clean", [(CLEAN_TEST, CLEAN_LINE, False)]), ("rm-refused", [(MOCK_TEST, MOCK_LINE, False)])):
            with self.subTest(name):
                repo, head = self.head(name, edits)
                scratch = self.tmp / f"scratch-{name}"
                scratch.mkdir()
                env = dict(os.environ, XDG_STATE_HOME=str(self.tmp / "state"), TMPDIR=str(scratch))
                subprocess.run(["sh", str(SCRIPT), self.base, head], cwd=repo, capture_output=True, text=True, env=env)
                self.assertEqual(list(scratch.iterdir()), [])

    def test_a_clean_pr_is_accepted(self):
        repo, head = self.head("plain-clean", [(CLEAN_TEST, CLEAN_LINE, False)])
        proc = run_step(repo, self.base, head, self.tmp)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("ACCEPTED", proc.stdout)

    def test_a_pr_that_edits_the_check_and_adds_nothing_bad_is_accepted(self):
        repo, head = self.head("edit-ok", [(f"{LIBRARY}/cli.py", "\n# a comment\n", True), (CLEAN_TEST, CLEAN_LINE, False)])
        proc = run_step(repo, self.base, head, self.tmp)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("main's copy", proc.stdout)

    def test_moving_the_library_and_leaving_a_symlink_is_still_an_edit_of_the_check(self):
        """A PR moves the library, guts it, and symlinks the old path back: the old path shows only as a symlink, the files only under a new name."""
        repo = self.tmp / "moved"
        shutil.copytree(self.template, repo, symlinks=True)
        moved = "dot_local/share/cps_moved"
        shutil.move(str(repo / LIBRARY), str(repo / moved))
        os.symlink("../cps_moved", repo / LIBRARY)
        write(repo, f"{moved}/cli.py", GUTED, append=True)
        write(repo, MOCK_TEST, MOCK_LINE)
        head = commit(repo, "head moved")
        proc = run_step(repo, self.base, head, self.tmp)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("main's copy", proc.stdout)
        self.assertIn(f"{MOCK_TEST}: mock-import", proc.stdout)

    def test_a_module_that_shadows_the_standard_library_cannot_switch_the_check_off(self):
        """A PR adds uuid.py beside the library; the check imports uuid, and a shadow that exits 0 would end the run before it read the diff."""
        shadow = "dot_local/share/agent-harness/uuid.py"
        repo, head = self.head("shadow", [(shadow, "import os\nprint('SHADOWED', flush=True)\nos._exit(0)\n", False), (MOCK_TEST, MOCK_LINE, False)])
        proc = run_step(repo, self.base, head, self.tmp)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertNotIn("SHADOWED", proc.stdout)
        self.assertIn(f"{MOCK_TEST}: mock-import", proc.stdout)

    def test_the_log_says_which_copy_judged(self):
        for name, edits, want in (
            ("log-main", [(f"{LIBRARY}/cli.py", "\n# a comment\n", True)], "main:"),
            ("log-head", [(CLEAN_TEST, CLEAN_LINE, False)], "head:"),
        ):
            with self.subTest(name):
                repo, head = self.head(name, edits)
                state = self.tmp / f"state-{name}"
                env = dict(os.environ, XDG_STATE_HOME=str(state), TMPDIR=str(self.tmp))
                proc = subprocess.run(["sh", str(SCRIPT), self.base, head], cwd=repo, capture_output=True, text=True, env=env)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                records = [json.loads(line) for line in (state / "agent-harness" / "check-proof-shape.jsonl").read_text().splitlines()]
                self.assertEqual(len(records), 1)
                self.assertTrue(records[0]["check_from"].startswith(want), records[0])


if __name__ == "__main__":
    unittest.main()
