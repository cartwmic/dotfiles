"""scripts/test-changed-seconds-refresh: the seconds table comes from passing dotfiles receipts, only for pool suites, and lists unmeasured pool suites in a
comment. Its output parses with the reader scripts/test-changed uses (suite_seconds)."""
import importlib.machinery
import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CI_LINUX = "#!/bin/sh\npython3 scripts/ci-par.py \\\n  tests/alpha \\\n  tests/beta || status=1\npython3 scripts/ci-par.py --shards 2 tests/kgate\n"


def row(suite, seconds, **over):
    base = {"sub": "run", "outcome": "pass", "repo": "dotfiles", "lock_wait_expired": False, "suite": suite, "seconds": seconds}
    base.update(over)
    return json.dumps(base)


class TestSecondsRefresh(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        root = Path(cls.tmp.name) / "repo"
        (root / "scripts").mkdir(parents=True)
        shutil.copy(REPO / "scripts/test-changed", root / "scripts/test-changed")
        shutil.copy(REPO / "scripts/check-untested-hunks.py", root / "scripts/check-untested-hunks.py")
        shutil.copy(REPO / "scripts/commit_range.py", root / "scripts/commit_range.py")
        shutil.copy(REPO / "scripts/test-changed-seconds-refresh", root / "scripts/test-changed-seconds-refresh")
        (root / "scripts/ci-linux.sh").write_text(CI_LINUX)
        rows = [
            row("tests/alpha", 10), row("tests/alpha", 20), row("tests/alpha", 30),
            row("tests/alpha", 999, outcome="fail"),
            row("tests/alpha", 999, repo="other"),
            row("tests/alpha", 999, lock_wait_expired=True),
            row("tests/not-in-pool", 5),
        ]
        receipts = Path(cls.tmp.name) / "suite-receipts.jsonl"
        receipts.write_text("\n".join(rows) + "\n")
        got = subprocess.run([sys.executable, str(root / "scripts/test-changed-seconds-refresh"), "--root", str(root), "--receipts", str(receipts)],
                             capture_output=True, text=True)
        assert got.returncode == 0, got.stderr
        cls.text = (root / "scripts/test-changed-seconds.txt").read_text()
        cls.root = root

    def test_median_of_passing_pool_suite_only(self):
        rows = [line for line in self.text.splitlines() if line and not line.startswith("#")]
        self.assertEqual(rows, ["tests/alpha 20.0"])

    def test_unmeasured_pool_suite_is_named_in_a_comment(self):
        self.assertIn("Unmeasured pool suites (1 of 2): tests/beta", self.text)

    def test_output_parses_with_the_selector_reader(self):
        loader = importlib.machinery.SourceFileLoader("ts_selector", str(REPO / "scripts/test-changed"))
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(module)
        self.assertEqual(module.suite_seconds(self.text), {"tests/alpha": 20.0})


if __name__ == "__main__":
    unittest.main()
