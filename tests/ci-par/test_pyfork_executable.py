"""scripts/ci-par-suites.py and scripts/ci-par-fork.py: with CI_PY_FORK_BIN set to an executable, a suite's (or a test module's) sys.executable
is that path, so its [sys.executable, ...] calls reach the warm python3. Unset, or not executable, it is the python that started the runner."""
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SUITES = ROOT / "scripts" / "ci-par-suites.py"
FORK = ROOT / "scripts" / "ci-par-fork.py"
sys.path.insert(0, str(ROOT / "scripts"))
import ci_pyfork  # noqa: E402  (scripts/ci_pyfork.py: which folders run real python3 when pyfork is on)
# This test can run inside a CI suite, where sys.executable is the shim: the runners are started with the real python3.
REAL = os.environ.get("CI_PY_FORK_REAL_PYTHON") or sys.executable
# The probe is read at import, as some test modules read sys.executable, and again at the test's run.
PROBE = textwrap.dedent("""\
    import os, sys, unittest
    EXE_AT_IMPORT = sys.executable
    class T(unittest.TestCase):
        def test_exe(self):
            with open(os.environ["EXE_OUT"], "w") as f:
                f.write(sys.executable + "\\n" + EXE_AT_IMPORT + "\\n")
    """)


class PyforkAsSysExecutable(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.shim = self.root / "pyfork-python3"
        self.shim.symlink_to(REAL)   # stands in for the shim: an executable path; the runner's child never runs it
        self.plain = self.root / "not-executable"
        self.plain.write_text("")
        (self.root / "suite").mkdir()
        (self.root / "suite" / "test_exe.py").write_text(PROBE)
        self.out = self.root / "exe.txt"
        # no CI variable of a CI run reaches the runner: the probe's ids and the server's variables stay out of it
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("CI_PY_FORK", "CI_IDS"))}
        self.env["EXE_OUT"] = str(self.out)
        self.real_exe = subprocess.run([REAL, "-c", "import sys; print(sys.executable)"], env=self.env, capture_output=True, text=True,
                                       check=True).stdout.strip()
        os.chmod(self.plain, 0o644)

    def tearDown(self):
        self.tmp.cleanup()

    def env_with(self, bin_path):
        env = dict(self.env)
        if bin_path is not None:
            env["CI_PY_FORK_BIN"] = str(bin_path)
        return env

    def run_suites(self, bin_path):
        r = subprocess.run([REAL, str(SUITES), "1", "suite"], cwd=self.root, env=self.env_with(bin_path), capture_output=True, text=True,
                           timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)[0]["rc"], 0, r.stdout)
        return self.out.read_text().splitlines()

    def run_fork(self, bin_path):
        r = subprocess.run([REAL, str(FORK), "suite", "test*.py", "0", "1", "suite"], cwd=self.root, env=self.env_with(bin_path),
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["results"][0]["rc"], 0, r.stdout)
        return self.out.read_text().splitlines()

    def test_a_suite_runs_with_the_shim_as_sys_executable_when_set(self):
        self.assertEqual(self.run_suites(self.shim), [str(self.shim), str(self.shim)])

    def test_a_suite_keeps_the_runners_python_when_unset_or_not_executable(self):
        for bin_path in (None, self.plain):
            with self.subTest(bin=bin_path):
                self.assertEqual(self.run_suites(bin_path), [self.real_exe, self.real_exe])

    def test_a_test_module_under_ci_par_fork_sees_the_shim_at_import_and_in_its_test_when_set(self):
        self.assertEqual(self.run_fork(self.shim), [str(self.shim), str(self.shim)])

    def test_a_test_module_under_ci_par_fork_keeps_the_runners_python_when_unset_or_not_executable(self):
        for bin_path in (None, self.plain):
            with self.subTest(bin=bin_path):
                self.assertEqual(self.run_fork(bin_path), [self.real_exe, self.real_exe])


class RealSuiteList(unittest.TestCase):
    """scripts/ci-pyfork-real.txt and scripts/ci_pyfork.py: a listed folder runs real python3, any other runs the shim (when set)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.shim_dir = Path(self.tmp.name) / "pyfork"
        self.shim_dir.mkdir()
        self.shim = str(self.shim_dir / "python3")
        os.symlink(sys.executable, self.shim)   # an executable at the shim's path; plan() reads only its path and whether it runs

    def tearDown(self):
        self.tmp.cleanup()

    def test_every_listed_folder_exists_and_says_why(self):
        listed = ci_pyfork.real_suites()
        self.assertTrue(listed, "the list is empty: the file is read from scripts/ci-pyfork-real.txt")
        for folder, reason in listed.items():
            with self.subTest(folder=folder):
                self.assertTrue((ROOT / folder).is_dir(), "a stale entry: this folder is gone; take it off scripts/ci-pyfork-real.txt")
                self.assertTrue(reason, "say on the line why the folder runs real python3")

    def test_a_listed_folder_runs_real_python3_and_another_runs_the_shim(self):
        env = {"CI_PY_FORK_BIN": self.shim, "CI_PY_FORK_SOCK": "/x/s", "CI_PY_FORK_REAL_PYTHON": sys.executable, "PATH": f"{self.shim_dir}:/opt/bin:/bin"}
        listed = next(iter(ci_pyfork.real_suites()))
        real = ci_pyfork.plan(listed, env)
        self.assertEqual((real["mode"], real["path"], real["executable"]), ("real", "/opt/bin:/bin", None))
        self.assertEqual(set(real["pop"]), {"CI_PY_FORK_SOCK", "CI_PY_FORK_BIN", "CI_PY_FORK_REAL_PYTHON"})
        served = ci_pyfork.plan("tests/not-on-the-list", env)
        self.assertEqual((served["mode"], served["path"], served["executable"]),
                         ("pyfork", f"{self.shim_dir}:{self.shim_dir}:/opt/bin:/bin", self.shim))
        self.assertEqual(served["pop"], ())

    def test_a_listed_folder_is_matched_as_the_runners_name_it(self):
        listed = next(iter(ci_pyfork.real_suites()))
        env = {"CI_PY_FORK_BIN": self.shim, "PATH": "/opt/bin"}
        for name in (listed + "/", "./" + listed):
            with self.subTest(name=name):
                self.assertEqual(ci_pyfork.plan(name, env)["mode"], "real")

    def test_with_no_shim_nothing_changes(self):
        self.assertEqual(ci_pyfork.plan("tests/not-on-the-list", {"PATH": "/opt/bin"}),
                         {"mode": "off", "path": None, "pop": (), "executable": None})
        listed = next(iter(ci_pyfork.real_suites()))
        self.assertEqual(ci_pyfork.plan(listed, {"CI_PY_FORK_BIN": "/no/such/shim"})["mode"], "off")

    def test_a_process_the_pool_starts_gets_the_shim_or_real_python3_by_folder(self):
        env = {"CI_PY_FORK_BIN": self.shim, "CI_PY_FORK_SOCK": "/x/s", "PATH": "/opt/bin"}
        exe, child_env = ci_pyfork.child("tests/not-on-the-list", env)
        self.assertEqual((exe, child_env["PATH"], "CI_PY_FORK_SOCK" in child_env), (self.shim, f"{self.shim_dir}:/opt/bin", True))
        listed = next(iter(ci_pyfork.real_suites()))
        exe, child_env = ci_pyfork.child(listed, env)
        self.assertEqual((exe, child_env["PATH"], "CI_PY_FORK_SOCK" in child_env), (sys.executable, "/opt/bin", False))
        self.assertEqual(env["PATH"], "/opt/bin", "child() changes a copy, not its argument")


if __name__ == "__main__":
    unittest.main()
