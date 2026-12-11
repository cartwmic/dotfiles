"""test-ledger Python hook (dot_local/share/test-ledger/hook/sitecustomize.py): the rows it writes, read back by ledger.read_rows.

Each case writes a small fixture test module into a scratch repo folder, runs it in a child Python with the hook on
PYTHONPATH and NOSKIP_ROOT / NOSKIP_OUT set, then reads the row files. The child clears NOSKIP_IN_TEST and NOSKIP_RUNNER_PID, because this
suite may itself be running under the hook (a runner's NOSKIP_RUNNER_PID makes every child inert).

    python3 -m unittest discover -s tests/test-ledger -v
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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


def assert_complete_run(testcase, out, expected):
    """One or more row files, each ending in a totals line (so none is ended early), and exactly the expected (test_id, result) rows."""
    files = sorted(Path(out, "test-results").glob("py-*.jsonl"))
    testcase.assertTrue(files, "no row file")
    for path in files:
        lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        testcase.assertEqual(lines[-1].get("kind"), "totals", path.name)
    testcase.assertEqual(sorted((row["test_id"], row["result"]) for row in read_all_rows(out)), sorted(expected))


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
        inproc.run(SCRIPT)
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
        assert_complete_run(self, out, [("probe_mod.py::probe_mod.Probe.test_body", "passed")])
        self.assertFalse(any(value and value.startswith(str(hook)) for _, value in hooked), hooked)

    def test_a_node_started_twice_inside_a_test_leaves_every_row(self):
        # Cause 4 (lead-turn-end), the mechanism only: inproc.py:343 resolves `node` on PATH to the python3 wrapper, and
        # jswrap.py:118/125 would exec over the test process. This case passes with the PATH strip; its control below takes the
        # strip out and fails. The link to the full-run fault is NOT confirmed (see docs/no-skip-gate.md, cause 4).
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

    def test_without_the_path_strip_the_third_node_call_ends_the_run(self):
        # Control for the case above: a copy of the hook with the PATH strip (sitecustomize.py, the _activate call of _strip_wrappers)
        # taken out. The first in-process node call starts the wrapper for real (inproc.py _STARTED); the second one runs the
        # wrapper in the test process (_plain), and jswrap.py:118/125 execs over that process: no "Ran 3 tests", no totals line.
        root = tempfile.mkdtemp(prefix="noskip-hook-nostrip-root-")
        out = tempfile.mkdtemp(prefix="noskip-hook-nostrip-out-")
        hook = hook_copy(root)
        site = hook / "sitecustomize.py"
        text = site.read_text(encoding="utf-8")
        self.assertEqual(text.count("    _strip_wrappers()\n"), 1)
        site.write_text(text.replace("    _strip_wrappers()\n", "    pass\n"), encoding="utf-8")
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
        rows = [json.loads(line) for p in Path(out, "test-results").glob("py-*.jsonl") for line in p.read_text(encoding="utf-8").splitlines()]
        self.assertEqual({r["test_id"]: r["result"] for r in rows if "result" in r},
                         {f"inproc_mod.py::inproc_mod.Twice.{name}": "passed" for name in ("test_a", "test_b")}, done.stderr)
        self.assertFalse(any(r.get("kind") == "totals" for r in rows))
        self.assertNotIn("Ran 3 tests", done.stderr)


def run_module(files, module):
    """Write files into a fresh folder and run `-m unittest module` there under the hook, with a clean environment.
    Returns (out, completed-process)."""
    root = tempfile.mkdtemp(prefix="noskip-hook-mod-root-")
    out = tempfile.mkdtemp(prefix="noskip-hook-mod-out-")
    for name, text in files.items():
        Path(root, name).write_text(text, encoding="utf-8")
    env = clean_env()
    env.update({"PYTHONPATH": str(HOOK), "NOSKIP_ROOT": root, "NOSKIP_OUT": out})
    done = subprocess.run([sys.executable, "-m", "unittest", module], cwd=root, env=env, capture_output=True, text=True, timeout=120)
    return out, done


class RunnerChildrenAndFixtures(unittest.TestCase):
    """Cases added after the fix in this change. They pin behaviour the fix already gives, so they were not shown failing first
    (docs/no-skip-gate.md, 'Gaps still open')."""

    def test_helper_child_records_even_when_the_parent_exports_runner_pid(self):
        # Cause 1 rule step 3: the runner exports NOSKIP_RUNNER_PID. run_fixture drops it, so its child still records.
        with mock.patch.dict(os.environ, {"NOSKIP_RUNNER_PID": "99999999"}):
            _root, out, done = run_fixture({})
        self.assertEqual(len(read_all_rows(out)), 5, done.stderr)

    def test_without_noskip_root_imports_match_the_plain_run(self):
        # Cause 1 unit case (b): no NOSKIP_ROOT, so the hook is inert and loads what a plain Python loads.
        code = "import sys; print([m for m in ('traceback', 'unittest', 'importlib.util', 'importlib.abc') if m in sys.modules])"
        root = tempfile.mkdtemp(prefix="noskip-hook-noroot-root-")
        out = tempfile.mkdtemp(prefix="noskip-hook-noroot-out-")
        plain = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=clean_env(), cwd=root, timeout=120)
        env = clean_env()
        env.update({"PYTHONPATH": str(HOOK), "NOSKIP_OUT": out})
        hooked = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, cwd=root, timeout=120)
        self.assertEqual(hooked.stdout, plain.stdout, hooked.stderr)
        self.assertFalse(Path(out, "test-results").exists())

    def test_a_nested_unittest_run_from_set_up_class_writes_no_row_file(self):
        # Cause 1 unit case (e): the nested -m unittest inherits NOSKIP_RUNNER_PID from the outer runner, so it is inert.
        outer = (
            "import os, subprocess, sys, unittest\n\n\n"
            "class Outer(unittest.TestCase):\n"
            "    @classmethod\n"
            "    def setUpClass(cls):\n"
            "        here = os.path.dirname(os.path.abspath(__file__))\n"
            "        subprocess.run([sys.executable, '-m', 'unittest', 'nested_mod'], cwd=here, capture_output=True, text=True, check=True)\n\n"
            "    def test_outer(self):\n"
            "        pass\n"
        )
        nested = "import unittest\n\n\nclass Nested(unittest.TestCase):\n    def test_nested(self):\n        pass\n"
        out, done = run_module({"outer_mod.py": outer, "nested_mod.py": nested}, "outer_mod")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(len(list(Path(out, "test-results").glob("py-*.jsonl"))), 1)
        self.assertEqual([row["test_id"] for row in read_all_rows(out)], ["outer_mod.py::outer_mod.Outer.test_outer"])

    def test_a_fork_made_inside_a_test_writes_nothing(self):
        # Cause 1 unit case (f): the child inherits the parent's NOSKIP_IN_TEST pid, so it records nothing. It ends with os._exit.
        forks = (
            "import os, unittest\n\n\n"
            "class Forks(unittest.TestCase):\n"
            "    def test_fork(self):\n"
            "        pid = os.fork()\n"
            "        if pid == 0:\n"
            "            class Inner(unittest.TestCase):\n"
            "                def test_inner(self):\n"
            "                    pass\n"
            "            unittest.TextTestRunner(stream=open(os.devnull, 'w')).run(unittest.defaultTestLoader.loadTestsFromTestCase(Inner))\n"
            "            os._exit(0)\n"
            "        os.waitpid(pid, 0)\n\n"
            "    def test_after(self):\n"
            "        pass\n"
        )
        out, done = run_module({"fork_mod.py": forks}, "fork_mod")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(len(list(Path(out, "test-results").glob("py-*.jsonl"))), 1)
        rows = {row["test_id"]: row["result"] for row in read_all_rows(out)}
        self.assertEqual(rows, {"fork_mod.py::fork_mod.Forks.test_fork": "passed", "fork_mod.py::fork_mod.Forks.test_after": "passed"})

    def test_an_empty_run_writes_no_row_file(self):
        # Rule step 5 (d): a process that imports unittest and runs no test leaves no file.
        out = tempfile.mkdtemp(prefix="noskip-hook-empty-out-")
        root = tempfile.mkdtemp(prefix="noskip-hook-empty-root-")
        env = clean_env()
        env.update({"PYTHONPATH": str(HOOK), "NOSKIP_ROOT": root, "NOSKIP_OUT": out})
        code = "import os, unittest\nunittest.TextTestRunner(stream=open(os.devnull, 'w')).run(unittest.TestSuite())\n"
        done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, cwd=root, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse(Path(out, "test-results").exists())

    def test_the_ci_par_listing_command_writes_no_row_file(self):
        # Rule step 5 (a): the LIST_TESTS command that scripts/ci-par.py runs for --per-test, --split and --shards.
        text = (ROOT / "scripts/ci-par.py").read_text(encoding="utf-8")
        listing = re.search(r'LIST_TESTS = """(.*?)"""', text, re.S).group(1)
        root = tempfile.mkdtemp(prefix="noskip-hook-list-root-")
        out = tempfile.mkdtemp(prefix="noskip-hook-list-out-")
        Path(root, "test_list.py").write_text(
            "import unittest\n\n\nclass L(unittest.TestCase):\n    def test_a(self):\n        pass\n\n    def test_b(self):\n        pass\n",
            encoding="utf-8")
        env = clean_env()
        env.update({"PYTHONPATH": str(HOOK), "NOSKIP_ROOT": root, "NOSKIP_OUT": out})
        done = subprocess.run([sys.executable, "-c", listing, "test*.py"], capture_output=True, text=True, env=env, cwd=root, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.splitlines(), ["test_list.L.test_a", "test_list.L.test_b"])
        self.assertFalse(Path(out, "test-results").exists())

    def test_a_wrapper_folder_through_a_symlink_or_listed_twice_is_also_hidden(self):
        # Cause 2 extra case: the wrapper folder reached through a symlink, and listed twice, is removed by realpath too.
        root = tempfile.mkdtemp(prefix="noskip-hook-symlink-root-")
        Path(root, "probe_mod.py").write_text(PROBE_FIXTURE, encoding="utf-8")
        hook = hook_copy(root)
        link = Path(root, "bin-link")
        link.symlink_to(hook / "bin", target_is_directory=True)
        out = tempfile.mkdtemp(prefix="noskip-hook-symlink-out-")

        plain_file = Path(root, "plain.jsonl")
        subprocess.run([sys.executable, "-m", "unittest", "probe_mod"], cwd=root, env=dict(clean_env(), PROBE=str(plain_file)),
                       capture_output=True, text=True, timeout=120)
        plain = [json.loads(line) for line in plain_file.read_text(encoding="utf-8").splitlines()]

        hooked_file = Path(root, "hooked.jsonl")
        env = clean_env()
        env.update({"PYTHONPATH": str(hook), "NOSKIP_ROOT": root, "NOSKIP_OUT": out, "PROBE": str(hooked_file),
                    "PATH": os.pathsep.join([str(link), str(hook / "bin"), str(hook / "bin"), env["PATH"]])})
        subprocess.run([sys.executable, "-m", "unittest", "probe_mod"], cwd=root, env=env, capture_output=True, text=True, timeout=120)
        hooked = [json.loads(line) for line in hooked_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(plain), 3)
        self.assertEqual(hooked, plain)
        assert_complete_run(self, out, [("probe_mod.py::probe_mod.Probe.test_body", "passed")])
        wrapper_dir = os.path.realpath(str(hook / "bin"))
        self.assertFalse(any(value and os.path.realpath(value).startswith(wrapper_dir) for _, value in hooked), hooked)

    def test_the_wrapper_folder_is_hidden_under_ci_par_suites_and_ci_par_fork(self):
        # Cause 2 unit cases through the two full-run parents. The wrapper folder comes by symlink and listed twice.
        # Each parent imports unittest, so it is the runner; its children record and the probe must match the no-hook run.
        for script in ("ci-par-suites.py", "ci-par-fork.py"):
            with self.subTest(script=script):
                root = tempfile.mkdtemp(prefix="noskip-hook-par-root-")
                Path(root, "suite_a").mkdir()
                Path(root, "suite_a", "test_probe.py").write_text(PROBE_FIXTURE, encoding="utf-8")
                hook = hook_copy(root)
                link = Path(root, "bin-link")
                link.symlink_to(hook / "bin", target_is_directory=True)
                out = tempfile.mkdtemp(prefix="noskip-hook-par-out-")
                args = ["2", "suite_a"] if script == "ci-par-suites.py" else ["suite_a", "test*.py", "0", "2", "probe"]
                script_path = str(ROOT / "scripts" / script)

                plain_file = Path(root, "plain.jsonl")
                plain = subprocess.run([sys.executable, script_path, *args], cwd=root, env=dict(clean_env(), PROBE=str(plain_file)),
                                       capture_output=True, text=True, timeout=300)
                hooked_file = Path(root, "hooked.jsonl")
                env = clean_env()
                env.update({"PYTHONPATH": str(hook), "NOSKIP_ROOT": root, "NOSKIP_OUT": out, "PROBE": str(hooked_file),
                            "PATH": os.pathsep.join([str(link), str(hook / "bin"), str(hook / "bin"), env["PATH"]])})
                hooked_run = subprocess.run([sys.executable, script_path, *args], cwd=root, env=env, capture_output=True, text=True, timeout=300)

                self.assertEqual(plain.returncode, 0, plain.stderr)
                self.assertEqual(hooked_run.returncode, 0, hooked_run.stderr)
                results = json.loads(hooked_run.stdout)
                results = results if script == "ci-par-suites.py" else results["results"]
                self.assertTrue(all(item["rc"] == 0 for item in results), results)
                self.assertFalse(any("a forked suite must start" in item.get("out", "") for item in results), results)

                def records(path):
                    return sorted(json.loads(line) for line in path.read_text(encoding="utf-8").splitlines())

                hooked = records(hooked_file)
                self.assertEqual(hooked, records(plain_file))
                wrapper_dir = os.path.realpath(str(hook / "bin"))
                self.assertFalse(any(value and os.path.realpath(value).startswith(wrapper_dir) for _, value in hooked), hooked)
                # One child run, one row file: a parent that leaves a start-only file would add a second one.
                files = list(Path(out, "test-results").glob("py-*.jsonl"))
                self.assertEqual(len(files), 1, [f.name for f in files])
                rows = read_all_rows(out)
                self.assertEqual([(row["test_id"], row["result"]) for row in rows], [("suite_a/test_probe.py::test_probe.Probe.test_body", "passed")])

    def _ci_par_parent_leaves_no_file_of_its_own(self, script, args):
        # Rule step 5 (b) and (c): the parent imports unittest, runs no test and forks its children outside any test.
        # Only the children may write row files. The parent's pid is the Popen pid, read from outside the process.
        root = tempfile.mkdtemp(prefix="noskip-hook-parent-root-")
        Path(root, "suite_a").mkdir()
        Path(root, "suite_a", "test_two.py").write_text(
            "import unittest\n\n\nclass Two(unittest.TestCase):\n"
            "    def test_a(self):\n        pass\n\n"
            "    def test_b(self):\n        pass\n",
            encoding="utf-8",
        )
        hook = hook_copy(root)
        out = tempfile.mkdtemp(prefix="noskip-hook-parent-out-")
        env = clean_env()
        env.update({"PYTHONPATH": str(hook), "NOSKIP_ROOT": root, "NOSKIP_OUT": out})
        proc = subprocess.Popen([sys.executable, str(ROOT / "scripts" / script), *args], cwd=root, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        _, stderr = proc.communicate(timeout=300)
        self.assertEqual(proc.returncode, 0, stderr)
        files = sorted(Path(out, "test-results").glob("py-*.jsonl"))
        self.assertTrue(files, "no child row file: the children recorded nothing")
        self.assertFalse([path.name for path in files if path.name.startswith(f"py-{proc.pid}-")], proc.pid)
        for path in files:
            lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(lines[0].get("kind"), "start", path.name)
            self.assertNotEqual(lines[0].get("pid"), proc.pid, path.name)
            self.assertEqual(lines[-1].get("kind"), "totals", path.name)
        rows = read_all_rows(out)
        self.assertEqual(sorted(row["test_id"] for row in rows),
                         ["suite_a/test_two.py::test_two.Two.test_a", "suite_a/test_two.py::test_two.Two.test_b"])
        self.assertTrue(all(row["result"] == "passed" for row in rows), rows)

    def test_the_ci_par_suites_parent_leaves_no_file_of_its_own(self):
        # Rule step 5 (b): the ci-par-suites.py parent (scripts/ci-par-suites.py:30 imports unittest) writes no row file.
        self._ci_par_parent_leaves_no_file_of_its_own("ci-par-suites.py", ["2", "suite_a"])

    def test_the_ci_par_fork_parent_leaves_no_file_of_its_own(self):
        # Rule step 5 (c): the ci-par-fork.py parent (scripts/ci-par-fork.py:24 imports unittest) writes no row file.
        # parts 0 forks one child per test id, so this case has two children, not one.
        self._ci_par_parent_leaves_no_file_of_its_own("ci-par-fork.py", ["suite_a", "test*.py", "0", "2", "two"])


ENDED_EXIT = (
    "import os\nimport unittest\n\n\nclass Ended(unittest.TestCase):\n"
    "    def test_a(self):\n        pass\n\n"
    "    def test_b(self):\n        os._exit(0)\n"
)
ENDED_KILL = (
    "import os\nimport signal\nimport unittest\n\n\nclass Killed(unittest.TestCase):\n"
    "    def test_a(self):\n        pass\n\n"
    "    def test_b(self):\n        os.kill(os.getpid(), signal.SIGKILL)\n"
)
ENDED_BETWEEN = (
    "import os\nimport unittest\n\n\nclass First(unittest.TestCase):\n"
    "    def test_a(self):\n        pass\n\n"
    "    @classmethod\n    def tearDownClass(cls):\n        os._exit(0)\n\n\n"
    "class Second(unittest.TestCase):\n    def test_b(self):\n        pass\n"
)


class EndedEarly(unittest.TestCase):
    """A process that dies part-way leaves a start line, its started lines and no totals line. Its file is read as ended early.
    Rows do not depend on atexit, so these children write no totals line at all."""

    def lines_of(self, out):
        files = sorted(Path(out, "test-results").glob("py-*.jsonl"))
        self.assertEqual(len(files), 1, [p.name for p in files])
        return [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines() if line.strip()], files[0]

    def test_os_exit_inside_a_test_leaves_a_start_line_and_a_started_line(self):
        out, done = run_module({"ended_mod.py": ENDED_EXIT}, "ended_mod")
        lines, _path = self.lines_of(out)
        self.assertEqual(lines[0]["kind"], "start", lines)
        self.assertIn({"kind": "started", "test_id": "ended_mod.py::ended_mod.Ended.test_b"}, lines)
        self.assertNotEqual(lines[-1].get("kind"), "totals", lines)
        folder = Path(out, "test-results")
        rows = ledger.read_job_rows(str(folder))
        self.assertEqual(sorted((r["test_id"], r["result"]) for r in rows),
                         [("ended_mod.py::ended_mod.Ended.test_a", "passed"), ("ended_mod.py::ended_mod.Ended.test_b", "unrecorded")])
        self.assertEqual(rows.ended_early[0]["last_test"], "ended_mod.py::ended_mod.Ended.test_b")

    def test_sigkill_inside_a_test_leaves_a_start_line_and_no_totals_line(self):
        out, done = run_module({"killed_mod.py": ENDED_KILL}, "killed_mod")
        lines, _path = self.lines_of(out)
        self.assertEqual(lines[0]["kind"], "start", lines)
        self.assertIn({"kind": "started", "test_id": "killed_mod.py::killed_mod.Killed.test_b"}, lines)
        self.assertNotEqual(lines[-1].get("kind"), "totals", lines)
        rows = ledger.read_job_rows(str(Path(out, "test-results")))
        self.assertEqual(rows.ended_early[0]["last_test"], "killed_mod.py::killed_mod.Killed.test_b")

    def test_a_process_that_dies_between_tests_is_ended_early_with_no_extra_row(self):
        out, done = run_module({"between_mod.py": ENDED_BETWEEN}, "between_mod")
        lines, _path = self.lines_of(out)
        self.assertEqual(lines[0]["kind"], "start", lines)
        self.assertNotEqual(lines[-1].get("kind"), "totals", lines)
        rows = ledger.read_job_rows(str(Path(out, "test-results")))
        self.assertEqual([r["test_id"] for r in rows], ["between_mod.py::between_mod.First.test_a"])
        self.assertEqual(rows.ended_early[0]["last_test"], "between tests")


NONODE_PROBE = (
    "import json, os, shutil, unittest\n\n"
    "SEEN = {'import': shutil.which('node')}\n\n\n"
    "class Probe(unittest.TestCase):\n"
    "    @classmethod\n"
    "    def setUpClass(cls):\n"
    "        SEEN['setUpClass'] = shutil.which('node')\n\n"
    "    def test_body(self):\n"
    "        SEEN['body'] = shutil.which('node')\n"
    "        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'seen.json'), 'w', encoding='utf-8') as f:\n"
    "            json.dump(SEEN, f)\n"
)


class NoRealNode(unittest.TestCase):
    """Cause 2 with no real node: when the wrapper folder is the only PATH entry, shutil.which("node") is None at import time,
    in setUpClass and in a test body. The wrapper is a real executable named node (hook_copy lays it out that way), so without the
    PATH strip which("node") finds it. The control shows that: with the strip taken out, the probe sees the wrapper."""

    def run_probe(self, strip):
        root = tempfile.mkdtemp(prefix="noskip-hook-nonode-root-")
        out = tempfile.mkdtemp(prefix="noskip-hook-nonode-out-")
        Path(root, "nonode_mod.py").write_text(NONODE_PROBE, encoding="utf-8")
        hook = hook_copy(root)
        if not strip:
            site = hook / "sitecustomize.py"
            text = site.read_text(encoding="utf-8")
            self.assertEqual(text.count("    _strip_wrappers()\n"), 1)
            site.write_text(text.replace("    _strip_wrappers()\n", "    pass\n"), encoding="utf-8")
        env = clean_env()
        env.update({"PYTHONPATH": str(hook), "NOSKIP_ROOT": root, "NOSKIP_OUT": out, "PATH": str(hook / "bin")})
        done = subprocess.run([sys.executable, "-m", "unittest", "nonode_mod"], cwd=root, env=env, capture_output=True, text=True, timeout=120)
        return root, out, done

    def test_every_probe_is_none_when_the_wrapper_folder_is_the_only_path_entry(self):
        root, out, done = self.run_probe(strip=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(Path(root, "seen.json").read_text(encoding="utf-8")),
                         {"import": None, "setUpClass": None, "body": None})
        assert_complete_run(self, out, [("nonode_mod.py::nonode_mod.Probe.test_body", "passed")])

    def test_without_the_strip_the_probe_finds_the_wrapper(self):
        # Control: the same run with the PATH strip taken out. Each probe then sees the wrapper, so the case above has teeth.
        root, _out, done = self.run_probe(strip=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        seen = json.loads(Path(root, "seen.json").read_text(encoding="utf-8"))
        self.assertTrue(all(value and value.endswith("node") for value in seen.values()), seen)


KB_FIXTURE = (
    "import os\nimport signal\nimport unittest\n\n\nclass Interrupted(unittest.TestCase):\n"
    "    def test_a(self):\n        pass\n\n"
    "    def test_b(self):\n        os.kill(os.getpid(), signal.SIGINT)\n\n"
    "    def test_c(self):\n        pass\n"
)


class InterruptedRun(unittest.TestCase):
    """A KeyboardInterrupt in the middle of test_b. unittest still calls stopTest, so test_b gets an unrecorded row with the reason
    "interrupted". It then calls stopTestRun in a finally, which used to write a totals line, so the file looked complete and
    test_c had no row at all. An interrupted run now gets no totals line: the reader reads the file as ended early, and the gate
    fails it by name. The atexit writer is kept only for a test still in progress at exit (it writes no totals then)."""

    def test_an_interrupted_run_is_ended_early_and_its_test_is_not_a_pass(self):
        out, done = run_module({"interrupted_mod.py": KB_FIXTURE}, "interrupted_mod")
        folder = Path(out, "test-results")
        files = sorted(folder.glob("py-*.jsonl"))
        self.assertEqual(len(files), 1, done.stderr)
        lines = [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertNotEqual(lines[-1].get("kind"), "totals", lines)
        rows = ledger.read_job_rows(str(folder))
        self.assertEqual(len(rows.ended_early), 1, rows.ended_early)
        self.assertEqual(sorted((r["test_id"], r["result"], r["reason"]) for r in rows),
                         [("interrupted_mod.py::interrupted_mod.Interrupted.test_a", "passed", ""),
                          ("interrupted_mod.py::interrupted_mod.Interrupted.test_b", "unrecorded", "interrupted")])


if __name__ == "__main__":
    unittest.main()
