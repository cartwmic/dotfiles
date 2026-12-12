"""The real-path drop check: @real_path marks at the merge base against the head commit (ledger.realpath_check).

Unit cases run ledger functions on a scratch git repo. CLI cases run dot_local/bin/executable_test-ledger gate on a
scratch repo and scratch XDG state. Nothing here reads a PR, posts a status or touches the real approvals file.

    python3 -m unittest discover -s tests/test-ledger -v
"""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "dot_local/share/test-ledger"))
import ledger  # noqa: E402

CLI = ROOT / "dot_local/bin/executable_test-ledger"
PR = 1715

TWO_MARKS = '''from real_path import real_path


class T:
    @real_path
    def test_browser_a(self):
        pass

    @real_path()
    def test_browser_b(self):
        pass

    def test_plain(self):
        pass
'''

ONE_MARK = '''from real_path import real_path


class T:
    @real_path
    def test_browser_a(self):
        pass

    def test_plain(self):
        pass
'''


def git(repo, *args):
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def commit_file(repo, relpath, text, message):
    path = Path(repo) / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    git(repo, "add", relpath)
    git(repo, "-c", "user.name=scratch", "-c", "user.email=scratch@example.invalid", "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def removed_hash(names):
    return hashlib.sha256(json.dumps(sorted(names)).encode("utf-8")).hexdigest()


class Names(unittest.TestCase):
    def test_names_are_qualified_by_class(self):
        self.assertEqual(ledger.real_path_names(TWO_MARKS), ["T.test_browser_a", "T.test_browser_b"])

    def test_a_function_nested_in_a_function_is_not_counted(self):
        text = ("from real_path import real_path\n\n\nclass T:\n    def test_outer(self):\n"
                "        @real_path\n        def helper(self):\n            pass\n")
        self.assertEqual(ledger.real_path_names(text), [])

    def test_count_matches_names(self):
        self.assertEqual(ledger.count_real_path(TWO_MARKS), 2)
        self.assertEqual(ledger.count_real_path(ONE_MARK), 1)


class ScratchRepo(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name) / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        self.base = commit_file(self.repo, "tests/test_a.py", TWO_MARKS, "base: two marks")

    def tearDown(self):
        self.tmp.cleanup()


class RealPathCheck(ScratchRepo):
    def test_equal_count_is_not_a_drop(self):
        head = commit_file(self.repo, "tests/test_b.py", "def test_x():\n    pass\n", "head: unrelated")
        out = ledger.realpath_check(str(self.repo), head, self.base, [], PR)
        self.assertEqual((out["base"], out["head"], out["drop"]), (2, 2, False))

    def test_drop_is_refused_until_an_accept_record_matches(self):
        head = commit_file(self.repo, "tests/test_a.py", ONE_MARK, "head: delete one mark")
        out = ledger.realpath_check(str(self.repo), head, self.base, [], PR)
        self.assertTrue(out["drop"])
        self.assertFalse(out["drop_accepted"])
        self.assertEqual(out["removed"], ["tests/test_a.py::T.test_browser_b"])
        self.assertIn("2 at the merge base, 1 here", out["ask"])

    def test_matching_accept_record_passes_the_drop(self):
        head = commit_file(self.repo, "tests/test_a.py", ONE_MARK, "head: delete one mark")
        removed = ["tests/test_a.py::T.test_browser_b"]
        record = {"kind": "realpath-drop", "pr": PR, "head": head, "base_count": 2, "head_count": 1,
                  "removed_hash": removed_hash(removed), "choice": "accept", "ts": "2026-12-10T00:00:00Z"}
        out = ledger.realpath_check(str(self.repo), head, self.base, [record], PR)
        self.assertTrue(out["drop_accepted"])

    def test_accept_record_for_another_pr_or_head_or_set_does_not_count(self):
        head = commit_file(self.repo, "tests/test_a.py", ONE_MARK, "head: delete one mark")
        good = {"kind": "realpath-drop", "pr": PR, "head": head, "base_count": 2, "head_count": 1,
                "removed_hash": removed_hash(["tests/test_a.py::T.test_browser_b"]), "choice": "accept"}
        for change in ({"pr": PR + 1}, {"head": "0" * 40}, {"removed_hash": "0" * 64}, {"choice": "hold"}):
            out = ledger.realpath_check(str(self.repo), head, self.base, [dict(good, **change)], PR)
            self.assertFalse(out["drop_accepted"], change)

    def test_an_unmarked_test_reusing_a_marked_name_is_a_drop(self):
        head = commit_file(self.repo, "tests/test_a.py", ONE_MARK.replace("test_plain", "test_browser_b"),
                           "head: rename the marked test")
        out = ledger.realpath_check(str(self.repo), head, self.base, [], PR)
        self.assertTrue(out["drop"])
        self.assertEqual(out["removed"], ["tests/test_a.py::T.test_browser_b"])

    def test_a_marked_file_that_no_longer_parses_is_refused(self):
        head = commit_file(self.repo, "tests/test_a.py", "@real_path\ndef broken(:\n", "head: broken")
        with self.assertRaises(ledger.Refused):
            ledger.realpath_check(str(self.repo), head, self.base, [], PR)


class GateCli(ScratchRepo):
    """gate on a selective run (no status is posted) with a real-path drop on a scratch repo."""

    def setUp(self):
        super().setUp()
        self.state = Path(self.tmp.name) / "state"
        self.env = dict(os.environ, XDG_STATE_HOME=str(self.state))
        self.approvals = Path(self.tmp.name) / "approvals.jsonl"
        self.approvals.write_text("", encoding="utf-8")

    def job(self):
        folder = self.state / "kgate" / "j1.out" / "test-results"
        folder.mkdir(parents=True, exist_ok=True)
        rows = [{"test_id": "tests/test_b.py::T.test_ok", "result": "passed"},
                {"kind": "totals", "rows": 1}]
        (folder / "py-1.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    def gate(self, head, base):
        run = Path(self.tmp.name) / "run.json"
        run.write_text(json.dumps({"commit": head, "merge_base": base, "pr": PR, "suites": ["tests/test_b.py"],
                                   "jobs": [{"node": "n1", "job_id": "j1", "state": "done", "exit": 0}]}),
                       encoding="utf-8")
        proc = subprocess.run([sys.executable, str(CLI), "gate", "--run", str(run), "--repo", str(self.repo),
                               "--approvals", str(self.approvals), "--today", "2026-12-10"],
                              capture_output=True, text=True, env=self.env, timeout=120)
        return proc.returncode, json.loads(proc.stdout)

    def test_selective_run_with_a_drop_exits_1_and_names_it(self):
        self.job()
        head = commit_file(self.repo, "tests/test_a.py", ONE_MARK, "head: delete one mark")
        code, out = self.gate(head, self.base)
        self.assertEqual(code, 1, out)
        self.assertEqual(out["gate"], "blocked")
        self.assertIn("2 at the merge base, 1 here", out["gate_reason"])

    def test_selective_run_without_a_drop_still_exits_0(self):
        self.job()
        head = commit_file(self.repo, "tests/test_b.py", "def test_ok():\n    pass\n", "head: unrelated")
        code, out = self.gate(head, self.base)
        self.assertEqual(code, 0, out)
        self.assertEqual(out["gate"], "selective run: no status is posted")
        self.assertFalse(out["realpath"]["drop"])

    def test_run_file_without_merge_base_is_not_checked_and_says_so(self):
        self.job()
        head = commit_file(self.repo, "tests/test_b.py", "def test_ok():\n    pass\n", "head: unrelated")
        run = Path(self.tmp.name) / "run.json"
        run.write_text(json.dumps({"commit": head, "pr": PR, "suites": ["tests/test_b.py"],
                                   "jobs": [{"node": "n1", "job_id": "j1", "state": "done", "exit": 0}]}),
                       encoding="utf-8")
        proc = subprocess.run([sys.executable, str(CLI), "judge", "--run", str(run), "--repo", str(self.repo),
                               "--approvals", str(self.approvals), "--today", "2026-12-10"],
                              capture_output=True, text=True, env=self.env, timeout=120)
        out = json.loads(proc.stdout)
        self.assertEqual(out["realpath"]["checked"], False)
        self.assertIn("no merge_base", out["realpath"]["why"])


if __name__ == "__main__":
    unittest.main()
