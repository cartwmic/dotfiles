"""test-ledger Python hook (dot_local/share/test-ledger/hook/sitecustomize.py): the rows it writes, read back by ledger.read_rows.

Each case writes a small fixture test module into a scratch repo folder, runs it in a child Python with the hook on
PYTHONPATH and NOSKIP_ROOT / NOSKIP_OUT set, then reads the row files. The child clears NOSKIP_IN_TEST and NOSKIP_RUNNER_PID, because this
suite may itself be running under the hook (a runner's NOSKIP_RUNNER_PID makes every child inert).

    python3 -m unittest discover -s tests/test-ledger -v
"""

import json
import os
import shutil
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
        env.pop("NOSKIP_RUNNER_PID", None)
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
        env.pop("NOSKIP_RUNNER_PID", None)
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
        env.pop("NOSKIP_RUNNER_PID", None)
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
        env.pop("NOSKIP_RUNNER_PID", None)
        env.pop("NOSKIP_ROOT", None)
        env.pop("NOSKIP_OUT", None)
        env.update({"PYTHONPATH": str(HOOK), "KGATE_OUT": out})
        subprocess.run([sys.executable, "-m", "unittest", "fixture_mod"], cwd=root, env=env,
                       capture_output=True, text=True, timeout=120)
        self.assertFalse(Path(out, "test-results").exists())


PROBE_FIXTURE = """
import json
import os
import shutil
import unittest


def probe(stage):
    with open(os.environ["PROBE"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps([stage, shutil.which("node")]) + "\\n")


probe("import")


class Probe(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        probe("setUpClass")

    def test_body(self):
        probe("body")
"""

INPROC_FIXTURE = """
import os
import sys
import unittest

sys.path.insert(0, os.environ["SUPPORT"])
import inproc  # noqa: E402

SCRIPT = os.path.join(os.environ["NOSKIP_ROOT"], "ask_node.py")


class Twice(unittest.TestCase):
    def test_a(self):
        inproc.run(SCRIPT)

    def test_b(self):
        inproc.run(SCRIPT)

    def test_c(self):
        pass
"""

ASK_NODE = "import subprocess\nsubprocess.run(['node', '--version'], capture_output=True, text=True)\n"


def clean_env():
    env = dict(os.environ)
    for name in ("NOSKIP_IN_TEST", "NOSKIP_RUNNER_PID", "NOSKIP_ROOT", "NOSKIP_OUT", "KGATE_OUT", "PYTHONPATH"):
        env.pop(name, None)
    return env


def hook_copy(root):
    """The hook as test-ledger's ship_hook lays it out in a clone: flat files, and bin/node and bin/bun with plain names, 0755."""
    dest = Path(root, ".no-skip-hook")
    dest.mkdir()
    shutil.copy(HOOK.parent / "ledger.py", dest)
    for path in HOOK.iterdir():
        if path.is_file():
            shutil.copy(path, dest)
    (dest / "bin").mkdir()
    for path in (HOOK / "bin").iterdir():
        target = dest / "bin" / path.name.replace("executable_", "", 1)
        shutil.copy(path, target)
        target.chmod(0o755)
    return dest


class HookInvisible(unittest.TestCase):
    """The hook must not change what a test sees: nothing loaded at start-up, and the wrapper folder off PATH inside a test."""

    def test_a_python_that_never_imports_unittest_loads_what_it_loads_without_the_hook(self):
        # Cause 1: hook/sitecustomize.py:16-23 imports unittest (which imports traceback) in every Python with the hook on PYTHONPATH.
        code = "import sys; print([m for m in ('traceback', 'unittest', 'importlib.util', 'importlib.abc') if m in sys.modules])"
        root = tempfile.mkdtemp(prefix="noskip-hook-plain-root-")
        out = tempfile.mkdtemp(prefix="noskip-hook-plain-out-")
        for extra in ({}, {"NOSKIP_IN_TEST": "1"}, {"NOSKIP_RUNNER_PID": "1"}):
            with self.subTest(extra=extra):
                env = clean_env()
                env.update(extra)
                plain = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, cwd=root, timeout=120)
                env.update({"PYTHONPATH": str(HOOK), "NOSKIP_ROOT": root, "NOSKIP_OUT": out})
                hooked = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, cwd=root, timeout=120)
                self.assertEqual(hooked.stdout, plain.stdout, hooked.stderr)
                self.assertNotIn("'unittest'", hooked.stdout)

    def test_a_test_sees_the_same_node_with_the_hook_as_without_it(self):
        # Cause 2 (container-mode FirstApplyHasNoNode, and pi-idle-rss, which resolve node the same way): runner.py:152 puts the
        # wrapper folder first on PATH, so shutil.which("node") in a test returns the wrapper.
        root = tempfile.mkdtemp(prefix="noskip-hook-path-root-")
        Path(root, "probe_mod.py").write_text(PROBE_FIXTURE, encoding="utf-8")
        hook = hook_copy(root)
        out = tempfile.mkdtemp(prefix="noskip-hook-path-out-")

        def probe(name, env):
            probe_file = Path(root, name)
            env = dict(env, PROBE=str(probe_file))
            subprocess.run([sys.executable, "-m", "unittest", "probe_mod"], cwd=root, env=env, capture_output=True, text=True, timeout=120)
            return [json.loads(line) for line in probe_file.read_text(encoding="utf-8").splitlines()]

        plain = probe("plain.jsonl", clean_env())
        env = clean_env()
        env.update({"PYTHONPATH": str(hook), "NOSKIP_ROOT": root, "NOSKIP_OUT": out,
                    "PATH": os.pathsep.join([str(hook / "bin"), env["PATH"]])})
        hooked = probe("hooked.jsonl", env)
        self.assertEqual(len(plain), 3)
        self.assertEqual(hooked, plain)
        self.assertFalse(any(value and value.startswith(str(hook)) for _, value in hooked), hooked)

    def test_a_node_started_twice_inside_a_test_leaves_every_row(self):
        # Cause 4 (lead-turn-end, full run): inproc.py:343 resolves `node` on PATH. With the wrapper folder first that is the
        # python3 wrapper, so inproc runs it inside the test process, and jswrap.py:118/125 execs over that process: no
        # stopTest, no stopTestRun, no totals line.
        root = tempfile.mkdtemp(prefix="noskip-hook-inproc-root-")
        out = tempfile.mkdtemp(prefix="noskip-hook-inproc-out-")
        hook = hook_copy(root)
        fake = Path(root, "fakebin")
        fake.mkdir()
        Path(fake, "node").write_text("#!/bin/sh\necho fake-node\n", encoding="utf-8")
        Path(fake, "node").chmod(0o755)
        Path(root, "inproc_mod.py").write_text(INPROC_FIXTURE, encoding="utf-8")
        Path(root, "ask_node.py").write_text(ASK_NODE, encoding="utf-8")
        env = clean_env()
        env.update({"PYTHONPATH": str(hook), "NOSKIP_ROOT": root, "NOSKIP_OUT": out, "SUPPORT": str(ROOT / "tests/support"),
                    "PATH": os.pathsep.join([str(hook / "bin"), str(fake), env["PATH"]])})
        done = subprocess.run([sys.executable, "-m", "unittest", "inproc_mod"], cwd=root, env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        rows = {row["test_id"]: row["result"] for row in read_all_rows(out)}
        self.assertEqual(rows, {f"inproc_mod.py::inproc_mod.Twice.{name}": "passed" for name in ("test_a", "test_b", "test_c")})


if __name__ == "__main__":
    unittest.main()
