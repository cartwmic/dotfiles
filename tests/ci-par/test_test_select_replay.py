"""scripts/test-select-replay: replays the plain selection on past commits of origin/main, in a small fixture repo. It must print the docs rule's three
groups (mixed commits it now selects, docs-only commits, other refusals), the docs-commit list, the grep of tests/, and the commits-not-calls note."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PASS = "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n"
CI_LINUX = "#!/bin/sh\nset -eu\npython3 scripts/ci-par.py \\\n  tests/alpha \\\n  tests/beta || status=1\n"


def git(root, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=root, check=True, capture_output=True)


class TestSelectReplay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        root = Path(cls.tmp.name) / "repo"
        (root / "scripts").mkdir(parents=True)
        for name in ("test-changed", "test-select-replay", "check-untested-hunks.py", "commit_range.py"):
            shutil.copy(REPO / "scripts" / name, root / "scripts" / name)
        (root / "scripts/ci-linux.sh").write_text(CI_LINUX)
        files = {"tests/alpha/test_alpha.py": PASS, "tests/alpha/data.txt": "a\n", "tests/beta/test_beta.py": PASS,
                 "tests/ci-par/test_mentions_plans.py": PASS + "# docs/plans\n",
                 "tests/beta/check_readme.sh": "#!/bin/sh\n# reads tests/README\n"}
        for name, text in files.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text)
        git(root, "init", "-q", "-b", "main")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "base")
        commits = [
            {"tests/alpha/data.txt": "b\n"},                                   # selects alpha with or without the docs rule
            {"tests/alpha/data.txt": "c\n", "docs/plans/x.md": "plan\n"},      # mixed: refuses unmapped without the rule, selects with it
            {"docs/plans/y.md": "plan\n"},                                     # docs-only: refuses empty either way
            {"docs/other.md": "x\n"},                                          # other: refuses unmapped either way
        ]
        for files_changed in commits:
            for path, text in files_changed.items():
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).write_text(text)
            git(root, "add", "-A")
            git(root, "commit", "-q", "-m", "change")
        git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
        cls.root = root

    def replay(self):
        env = dict(os.environ, XDG_STATE_HOME=str(Path(self.tmp.name) / "state"))
        got = subprocess.run(["python3", str(self.root / "scripts/test-select-replay"), "-n", "4"], cwd=self.root, capture_output=True, text=True, env=env)
        self.assertEqual(got.returncode, 0, got.stderr)
        return got.stdout

    def test_prints_the_three_groups_and_the_grep(self):
        out = self.replay()
        self.assertIn("mixed commits the docs rule now selects: 1", out)
        self.assertIn("docs-only commits (still refuse as empty, so the full check): 1", out)
        self.assertIn("other refusals by kind: {'unmapped': 1}", out)
        self.assertIn("with the docs rule: 2 of 4 commits refuse", out)
        self.assertIn("without the docs rule: 3 of 4 commits refuse", out)
        self.assertIn("tests/ci-par/test_mentions_plans.py", out)
        self.assertIn("tests/beta/check_readme.sh", out)   # a reader that is not a Python file
        self.assertIn("counts commits, not list calls", out)

    def test_each_run_leaves_one_json_line_in_the_replay_log(self):
        log = Path(self.tmp.name) / "state/test-select/replays.jsonl"
        log.unlink(missing_ok=True)
        self.replay()
        lines = log.read_text().splitlines()
        self.assertEqual(len(lines), 1)
        rec = json.loads(lines[0])
        head = subprocess.run(["git", "rev-parse", "origin/main"], cwd=self.root, capture_output=True, text=True).stdout.strip()
        self.assertEqual((rec["action"], rec["outcome"], rec["revision"], rec["n"], rec["commits"]), ("replay", "done", head, 4, 4))
        self.assertEqual((rec["refused_with_docs_rule"], rec["refused_without_docs_rule"], rec["mixed_newly_selected"], rec["docs_only"]), (2, 3, 1, 1))
        self.assertIn("utc", rec)


if __name__ == "__main__":
    unittest.main()
