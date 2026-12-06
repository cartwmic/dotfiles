"""Every read of the repo table in ci-main-status goes through repos(), the call-time view that leaves out `coordinator` on the personal profile.

REPOS itself is never changed (a caller that imports it sees the whole table), so a call site that reads REPOS directly would still reach the coordinator on personal. These tests replace
repos() with a one-row table that holds a name REPOS does not: a site that reads REPOS cannot find it.

    python3 tests/ci-main-status/test_repos_call_sites.py
"""
import contextlib
import importlib.machinery
import importlib.util
import io
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "dot_local/bin/executable_ci-main-status"
SHA = "a" * 40


def load():
    loader = importlib.machinery.SourceFileLoader("ci_main_status_call_sites", str(SCRIPT))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


class CallSites(unittest.TestCase):
    def setUp(self):
        self.m = load()

    def table(self, rows):
        self.m.repos = lambda: rows

    def test_thread_repo_reads_the_gitea_names_from_repos(self):
        self.table({"zzz": {"gitea": "cartwmic/zzz"}})
        self.assertEqual(self.m.thread_repo("zzz"), ("cartwmic/zzz", True))
        self.assertEqual(self.m.thread_repo("cartwmic/zzz"), ("cartwmic/zzz", True))
        self.assertEqual(self.m.thread_repo("cartwmic/other"), ("cartwmic/other", False))

    def test_check_and_describe_look_a_name_up_in_repos(self):
        self.table({"zzz": None})
        self.assertEqual(self.m.check("zzz"), (0, ["zzz: n/a (gate is per-PR only)"]))
        code, lines = self.m.describe("zzz")
        self.assertEqual((code, lines), (0, ["zzz: n/a (gate is per-PR only)"]))

    def test_contains_finds_the_repo_by_its_slug_in_repos(self):
        self.table({"zzz": {"github": "cartwmic/zzz"}})
        calls = []
        self.m.green_containing = lambda name, sha: calls.append((name, sha)) or (0, ["zzz: yes"], True)
        self.m.append_log = lambda *a, **k: None
        self.m.hidden_log_path = lambda: "/dev/null"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = self.m.contains_main(["--tip", "cartwmic/zzz", "--contains", SHA])
        self.assertEqual((code, calls), (0, [("zzz", SHA)]))
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.m.contains_main(["--tip", "cartwmic/dotfiles", "--contains", SHA]), 2)  # a name outside this table is wrong usage


if __name__ == "__main__":
    unittest.main()
