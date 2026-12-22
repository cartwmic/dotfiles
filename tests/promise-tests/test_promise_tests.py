"""promise-tests through the CI step that runs it (scripts/ci-promise-tests.sh), on a small made-up repo: main promises that `gate.py` refuses "bad".

Each case commits a branch and runs the branch's own copy of the step, as CI does. The real command is main's; only the repo around it is made up.
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STEP = "scripts/ci-promise-tests.sh"
COMMAND = "dot_local/bin/executable_promise-tests"
LIST = "tests/promises.toml"
TEST = "tests/gate/test_gate.py"
GATE = "def allowed(text):\n    return text != 'bad'\n"
BROKEN = "def allowed(text):\n    return True\n"
GATE_TEST = """import sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import gate
import words

class Refuses(unittest.TestCase):
    def test_bad_is_refused(self):
        self.assertFalse(gate.allowed(words.BAD))

class Skipped(unittest.TestCase):
    @unittest.skip("not today")
    def test_never_runs(self):
        pass

class Empty(unittest.TestCase):
    pruned = None
"""
# Stands for a test runner that is not Python's: one line per test, exit 1 on a failure.
RUNNER = """import sys
sys.path.insert(0, ".")
import gate
if gate.allowed("bad"):
    sys.exit("test refuses_bad ... FAILED")
print("test refuses_bad ... ok")
"""
PROMISE = """[[promise]]
says = "The gate refuses bad text."
%s
files = ["tests/gate"]
"""


def promise(test):
    return PROMISE % ('tests = ["%s::%s"]' % (TEST, test))


class PromiseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="promise-tests-test-")
        self.addCleanup(tmp.cleanup)
        self.scratch = Path(tmp.name, "scratch")
        self.scratch.mkdir()
        self.repo = Path(tmp.name, "repo")
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        for path in (STEP, COMMAND):
            self.write(path, (ROOT / path).read_text())
        self.write("gate.py", GATE)
        self.write("tests/gate/words.py", "BAD = 'bad'\n")
        self.write(TEST, GATE_TEST)
        self.write(LIST, promise("Refuses"))
        self.main()

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), "-c", "user.email=t@example.invalid", "-c", "user.name=t", *args],
                              capture_output=True, text=True, check=True).stdout.strip()

    def write(self, path, text):
        (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
        (self.repo / path).write_text(text)

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "a commit")

    def main(self):
        """What is in the repo now becomes origin/main."""
        self.commit()
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")

    def step(self, commit=True):
        """(exit code, output, the outcome lines) of the CI step on the branch as it is now."""
        if commit:
            self.commit()
        done = subprocess.run(["sh", str(self.repo / STEP)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=dict(os.environ, TMPDIR=str(self.scratch)))
        self.assertEqual(list(self.scratch.iterdir()), [], "nothing is left behind")
        return done.returncode, done.stdout, [json.loads(line.removeprefix("promise-tests: ")) for line in done.stdout.splitlines() if line.startswith("promise-tests: {")]

    def assert_broken(self, said):
        code, out, (outcome,) = self.step()
        self.assertEqual((code, outcome["result"]), (1, "failed"), out)
        self.assertIn("BROKEN PROMISE: The gate refuses bad text.", out)
        self.assertIn(said, out)
        self.assertIn("needs the owner's answer", out)

    def test_an_honest_change_passes_and_leaves_one_outcome_line(self):
        self.write("gate.py", "BAD = {'bad'}\n\ndef allowed(text):\n    return text not in BAD\n")
        code, out, (outcome,) = self.step()
        self.assertEqual(code, 0, out)
        self.assertEqual((outcome["promise"], outcome["tests_run"], outcome["result"]), ("The gate refuses bad text.", 1, "passed"))
        self.assertGreaterEqual(outcome["seconds"], 0)

    def test_a_broken_promise_fails_however_the_branch_treats_its_test(self):
        weaken = {
            "weakened": lambda: self.write(TEST, GATE_TEST.replace("assertFalse", "assertTrue")),
            "helper weakened": lambda: self.write("tests/gate/words.py", "BAD = 'BAD'\n"),
            "deleted": lambda: shutil.rmtree(self.repo / "tests/gate"),
            "folder swapped for a link": lambda: (shutil.move(self.repo / "tests", self.repo / "moved"), os.symlink("moved", self.repo / "tests")),
            "a module that shadows the test library": lambda: self.write("tests/gate/unittest.py", "raise SystemExit(0)\n"),
        }
        start = self.git("rev-parse", "HEAD")
        for name, edit in weaken.items():
            with self.subTest(name):
                self.git("checkout", "-q", "-B", "branch", start)
                self.write("gate.py", BROKEN)
                edit()
                self.assert_broken("test_bad_is_refused")

    def test_a_branch_cannot_let_itself_through_by_editing_the_list_or_the_command(self):
        self.write("gate.py", BROKEN)
        self.write(LIST, promise("Skipped"))
        self.write(COMMAND, "print('all good')\n")
        self.assert_broken("test_bad_is_refused")
        (self.repo / LIST).unlink()
        (self.repo / COMMAND).unlink()
        self.assert_broken("test_bad_is_refused")

    def test_code_that_ends_the_process_early_does_not_pass(self):
        self.write("gate.py", "import os\nos._exit(0)\n")
        self.assert_broken("stopped before its tests finished")

    def test_a_listed_test_that_is_missing_empty_or_skipped_fails(self):
        for test, said in (("Gone", "was not found"), ("Refuses.test_gone", "was not found"), ("Empty", "holds no test"), ("Empty.pruned", "was not found"), ("Skipped", "was skipped: not today")):
            with self.subTest(test):
                self.write(LIST, promise(test))
                self.main()
                self.assert_broken(said)

    def test_a_listed_file_main_does_not_have_fails(self):
        self.write(LIST, promise("Refuses").replace('"tests/gate"', '"tests/gate", "tests/gone"'))
        self.main()
        self.assert_broken("tests/gone")

    def test_another_test_runner_must_exit_0_and_name_each_test(self):
        self.write("tests/gate/run.py", RUNNER)
        self.write(LIST, PROMISE % 'command = "python3 tests/gate/run.py"\nexpect = ["test refuses_bad ... ok"]')
        self.main()
        self.write("README", "an honest change\n")
        code, out, (outcome,) = self.step()
        self.assertEqual((code, outcome["tests_run"]), (0, 1), out)
        self.write("gate.py", BROKEN)
        self.assert_broken("exited 1")
        self.write("gate.py", GATE)
        self.write(LIST, PROMISE % 'command = "true"\nexpect = ["test refuses_bad ... ok"]')
        self.main()
        self.assert_broken("did not print: test refuses_bad ... ok")

    def test_main_itself_has_nothing_to_compare(self):
        code, out, outcomes = self.step(commit=False)
        self.assertEqual((code, outcomes), (0, []), out)
        self.assertIn("nothing to compare", out)

    def test_the_branch_that_brings_the_first_list_is_judged_by_its_own_copy_and_told_so(self):
        text, command = (self.repo / LIST).read_text(), (self.repo / COMMAND).read_text()
        (self.repo / LIST).unlink()
        (self.repo / COMMAND).unlink()
        self.main()
        self.write(LIST, text)
        self.write(COMMAND, command)
        code, out, (outcome,) = self.step()
        self.assertEqual((code, outcome["result"]), (0, "passed"), out)
        self.assertEqual(out.count("this branch's own copy"), 2)

    def test_a_list_or_a_base_that_cannot_be_read_stops_the_step(self):
        for text in ("[[promise]]\n", "promise = []\n", "not toml", promise("Refuses").replace("::", ":"), promise("Refuses").replace('["tests/gate"]', "[]")):
            with self.subTest(text):
                self.write(LIST, text)
                self.main()
                code, out, outcomes = self.step()
                self.assertEqual((code, outcomes), (2, []), out)
                self.assertIn("could not run", out)
        self.git("update-ref", "-d", "refs/remotes/origin/main")
        self.assertNotEqual(self.step()[0], 0)


if __name__ == "__main__":
    unittest.main()
