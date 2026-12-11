"""test-ledger Python hook (dot_local/share/test-ledger/hook/sitecustomize.py): the rows it writes, read back by ledger.read_rows.

Each case writes a small fixture test module into a scratch repo folder, runs it in a child Python with the hook on
PYTHONPATH and NOSKIP_ROOT / NOSKIP_OUT set, then reads the row files. The child clears NOSKIP_IN_TEST, because this
suite may itself be running under the hook.

    python3 -m unittest discover -s tests/test-ledger -v
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / "dot_local/share/test-ledger/hook"
sys.path.insert(0, str(ROOT / "dot_local/share/test-ledger"))
import ledger  # noqa: E402

FIXTURE = '''
import unittest


class Plain(unittest.TestCase):
    def test_pass(self):
        pass

    def test_skip(self):
        self.skipTest("macOS only")

    def test_fail(self):
        self.fail("boom")


class NoBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raise unittest.SkipTest("no browser on this node")

    def test_one(self):
        pass

    def test_two(self):
        pass
'''


def run_fixture(env_extra, drop_in_test=True):
    """Run the fixture in a child Python. Returns (root, out, completed-process)."""
    root = tempfile.mkdtemp(prefix="noskip-hook-root-")
    out = tempfile.mkdtemp(prefix="noskip-hook-out-")
    Path(root, "fixture_mod.py").write_text(FIXTURE, encoding="utf-8")
    env = dict(os.environ)
    if drop_in_test:
        env.pop("NOSKIP_IN_TEST", None)
    env.update({"PYTHONPATH": str(HOOK), "NOSKIP_ROOT": root, "NOSKIP_OUT": out})
    env.update(env_extra)
    done = subprocess.run([sys.executable, "-m", "unittest", "fixture_mod"], cwd=root, env=env,
                          capture_output=True, text=True, timeout=120)
    return root, out, done


def read_all_rows(out):
    """Every row file under out/test-results, parsed by the same reader test-ledger uses. A bad file raises Refused."""
    folder = Path(out, "test-results")
    rows = []
    for path in sorted(folder.glob("py-*.jsonl")):
        rows.extend(ledger.read_rows(path.read_text(encoding="utf-8"), str(path)))
    return rows


class HookRows(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root, cls.out, cls.done = run_fixture({})
        cls.rows = {row["test_id"]: row for row in read_all_rows(cls.out)}

    def test_child_run_exit_is_expected(self):
        # The fixture has one failing test, so the child must exit 1 and print its own summary.
        self.assertEqual(self.done.returncode, 1, self.done.stderr)

    def test_rows_read_back_through_ledger(self):
        # Plain has 3 tests, NoBrowser has 2 (its class-level skip gives one row per method): 5 rows, no more.
        self.assertEqual(len(self.rows), 5, json.dumps(sorted(self.rows)))

    def test_passed_row(self):
        self.assertEqual(self.rows["fixture_mod.py::fixture_mod.Plain.test_pass"]["result"], "passed")

    def test_skipped_row_keeps_reason(self):
        row = self.rows["fixture_mod.py::fixture_mod.Plain.test_skip"]
        self.assertEqual((row["result"], row["reason"]), ("skipped", "macOS only"))

    def test_failed_row(self):
        self.assertEqual(self.rows["fixture_mod.py::fixture_mod.Plain.test_fail"]["result"], "failed")

    def test_class_level_skip_gives_one_row_per_method(self):
        for name in ("test_one", "test_two"):
            row = self.rows[f"fixture_mod.py::fixture_mod.NoBrowser.{name}"]
            self.assertEqual((row["result"], row["reason"]), ("skipped", "no browser on this node"))

    def test_real_path_defaults_false(self):
        self.assertTrue(all(row["real_path"] is False for row in self.rows.values()))


class HookOff(unittest.TestCase):
    def test_inside_a_test_writes_nothing(self):
        # A process started with NOSKIP_IN_TEST set (a test's own child, or a nested runner) writes no rows.
        _root, out, done = run_fixture({"NOSKIP_IN_TEST": "1"}, drop_in_test=False)
        self.assertFalse(Path(out, "test-results").exists(), done.stderr)

    def test_no_out_dir_writes_nothing(self):
        root = tempfile.mkdtemp(prefix="noskip-hook-noout-")
        Path(root, "fixture_mod.py").write_text(FIXTURE, encoding="utf-8")
        env = dict(os.environ)
        env.pop("NOSKIP_IN_TEST", None)
        env.pop("NOSKIP_OUT", None)
        env.pop("KGATE_OUT", None)  # a kgate pod sets this; with it gone there is no output folder at all
        env.update({"PYTHONPATH": str(HOOK), "NOSKIP_ROOT": root})
        subprocess.run([sys.executable, "-m", "unittest", "fixture_mod"], cwd=root, env=env,
                       capture_output=True, text=True, timeout=120)
        self.assertFalse(any(Path(root).glob("**/test-results")))

    def test_kgate_out_alone_receives_the_rows(self):
        # Inside a kgate pod only KGATE_OUT is set; with NOSKIP_ROOT the rows land in KGATE_OUT, nowhere else.
        root = tempfile.mkdtemp(prefix="noskip-hook-kgate-root-")
        out = tempfile.mkdtemp(prefix="noskip-hook-kgate-out-")
        Path(root, "fixture_mod.py").write_text(FIXTURE, encoding="utf-8")
        env = dict(os.environ)
        env.pop("NOSKIP_IN_TEST", None)
        env.pop("NOSKIP_OUT", None)
        env.update({"PYTHONPATH": str(HOOK), "NOSKIP_ROOT": root, "KGATE_OUT": out})
        subprocess.run([sys.executable, "-m", "unittest", "fixture_mod"], cwd=root, env=env,
                       capture_output=True, text=True, timeout=120)
        self.assertEqual(len(read_all_rows(out)), 5)
        self.assertFalse(any(Path(root).glob("**/test-results")))

    def test_kgate_out_without_noskip_root_writes_nothing(self):
        # The pod-wide KGATE_OUT alone must not switch the hook on: ordinary kgate runs stay unrecorded.
        out = tempfile.mkdtemp(prefix="noskip-hook-kgate-only-")
        root = tempfile.mkdtemp(prefix="noskip-hook-kgate-only-root-")
        Path(root, "fixture_mod.py").write_text(FIXTURE, encoding="utf-8")
        env = dict(os.environ)
        env.pop("NOSKIP_IN_TEST", None)
        env.pop("NOSKIP_ROOT", None)
        env.pop("NOSKIP_OUT", None)
        env.update({"PYTHONPATH": str(HOOK), "KGATE_OUT": out})
        subprocess.run([sys.executable, "-m", "unittest", "fixture_mod"], cwd=root, env=env,
                       capture_output=True, text=True, timeout=120)
        self.assertFalse(Path(out, "test-results").exists())


if __name__ == "__main__":
    unittest.main()
