"""promise-tests through the CI step that runs it (scripts/ci-promise-tests.sh), on a small made-up repo: main promises that `gate.py` refuses "bad".

Each case commits a branch and runs the branch's own copy of the step, as CI does. The real command is main's; only the repo around it is made up.
"""
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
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
        self.log = Path(tmp.name, "state/promise-tests/log.jsonl")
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

    def step(self, commit=True, run=STEP):
        """(exit code, output, the record) of the CI step on the branch as it is now. Every run leaves one record, the same line in the log and in the output."""
        if commit:
            self.commit()
        before = self.records()
        done = subprocess.run(["sh", str(self.repo / run)], cwd=self.repo, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                              env=dict(os.environ, TMPDIR=str(self.scratch), XDG_STATE_HOME=str(self.log.parents[1])))
        self.assertEqual(list(self.scratch.iterdir()), [], "nothing is left behind")
        new = self.records()[len(before):]
        self.assertEqual([line for line in done.stdout.splitlines() if line.startswith("promise-tests: {")], ["promise-tests: " + line for line in new], done.stdout)
        self.assertEqual(len(new), 1, done.stdout)
        record = json.loads(new[0])
        self.assertEqual(record["exit"], done.returncode)
        return done.returncode, done.stdout, record

    def records(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def assert_broken(self, said):
        code, out, record = self.step()
        self.assertEqual((code, record["outcome"], [p["result"] for p in record["promises"]]), (1, "broken", ["failed"]), out)
        self.assertIn("BROKEN PROMISE: The gate refuses bad text.", out)
        self.assertIn(said, out)
        self.assertIn("needs the owner's answer", out)

    def test_an_honest_change_passes_and_the_record_says_what_ran(self):
        self.git("remote", "add", "origin", "https://user:secret@example.invalid/someone/project.git")
        self.write("gate.py", "BAD = {'bad'}\n\ndef allowed(text):\n    return text not in BAD\n")
        code, out, record = self.step()
        self.assertEqual((code, record["outcome"]), (0, "kept"), out)
        (outcome,) = record["promises"]
        self.assertEqual((outcome["promise"], outcome["tests_run"], outcome["result"]), ("The gate refuses bad text.", 1, "passed"))
        self.assertEqual((record["repo"], record["head"], record["base"]), ("someone/project", self.git("rev-parse", "HEAD"), self.git("rev-parse", "origin/main")))
        self.assertRegex(record["utc"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertGreaterEqual(record["duration_s"], outcome["seconds"])
        self.assertNotEqual(self.step()[2]["run"], record["run"])
        self.assertNotIn("test_bad_is_refused", self.log.read_text())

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

    def test_a_test_process_that_fails_after_its_tests_does_not_pass(self):
        self.write("gate.py", "import atexit, os\natexit.register(os._exit, 7)\n" + GATE)
        self.assert_broken("exited 7")

    def test_the_listed_file_comes_from_main_and_nothing_with_its_name_runs_instead(self):
        """The list names the test file only: no `files` for its folder, so the branch can add what it likes beside it."""
        weak = "import unittest\n\nclass Refuses(unittest.TestCase):\n    def test_bad_is_refused(self):\n        pass\n"
        stand_ins = {
            "the file itself edited": lambda: self.write(TEST, weak),
            "a package of the same name": lambda: self.write(TEST.replace(".py", "/__init__.py"), weak),
            "a module of the same name in the repo's root": lambda: self.write("test_gate.py", weak),
            "a module that shadows a library": lambda: self.write("tests/gate/tempfile.py", "raise SystemExit(0)\n"),
            "a compiled file that skips the check of its source": lambda: self.compiled(weak),
        }
        self.write(LIST, re.sub("files = .*", "", promise("Refuses")))
        self.main()
        start = self.git("rev-parse", "HEAD")
        for name, add in stand_ins.items():
            with self.subTest(name):
                self.git("checkout", "-q", "-B", "branch", start)
                self.write("gate.py", "import tempfile\n" + BROKEN)
                add()
                self.assert_broken("test_bad_is_refused")

    def compiled(self, text):
        self.write("weak.py", text)
        cache = importlib.util.cache_from_source(str(self.repo / TEST))
        subprocess.run([sys.executable, "-c", "import py_compile, sys; py_compile.compile(sys.argv[1], sys.argv[2], invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)",
                        str(self.repo / "weak.py"), cache], check=True)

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
        code, out, record = self.step()
        self.assertEqual((code, record["promises"][0]["tests_run"]), (0, 1), out)
        self.write("gate.py", BROKEN)
        self.assert_broken("exited 1")
        self.write("gate.py", GATE)
        self.write(LIST, PROMISE % 'command = "true"\nexpect = ["test refuses_bad ... ok"]')
        self.main()
        self.assert_broken("did not print: test refuses_bad ... ok")

    def test_main_itself_has_nothing_to_compare(self):
        code, out, record = self.step(commit=False)
        self.assertEqual((code, record["outcome"], record["promises"]), (0, "nothing-to-compare", []), out)
        self.assertIn("nothing to compare", out)

    def test_the_branch_that_brings_the_first_list_is_judged_by_its_own_copy_and_told_so(self):
        text, command = (self.repo / LIST).read_text(), (self.repo / COMMAND).read_text()
        (self.repo / LIST).unlink()
        (self.repo / COMMAND).unlink()
        self.main()
        self.write(LIST, text)
        self.write(COMMAND, command)
        code, out, record = self.step()
        self.assertEqual((code, record["outcome"]), (0, "kept"), out)
        self.assertEqual(out.count("this branch's own copy"), 2)

    def test_a_list_or_a_base_that_cannot_be_read_stops_the_step_and_is_recorded(self):
        self.write(LIST, "not toml")
        self.main()
        code, out, record = self.step()
        self.assertEqual((code, record["outcome"], record["promises"]), (2, "could-not-run", []), out)
        self.assertIn("cannot be read", record["reason"])
        self.git("update-ref", "-d", "refs/remotes/origin/main")
        code, out, record = self.step()
        self.assertEqual((code, record["outcome"]), (2, "could-not-run"), out)
        self.assertIn("merge-base", record["reason"])

    def test_the_line_the_docs_give_another_repo_works_and_leaves_nothing_behind(self):
        blocks = re.findall(r"```sh\n(.*?)```", (ROOT / "docs/promise-tests.md").read_text(), re.S)
        (block,) = [b for b in blocks if "git show" in b]
        self.assertNotIn("/tmp/", block, "two jobs on one machine would share it")
        self.write("scripts/promise-tests", (self.repo / COMMAND).read_text())
        self.write("scripts/test.sh", "set -eu\n" + block)
        self.main()
        self.write("README", "an honest change\n")
        self.assertEqual(self.step(run="scripts/test.sh")[0], 0)
        self.write("gate.py", BROKEN)
        self.write("scripts/promise-tests", "print('all good')\n")
        self.assertEqual(self.step(run="scripts/test.sh")[0], 1)


class ReadList(unittest.TestCase):
    loader = SourceFileLoader("promise_tests_command", str(ROOT / COMMAND))
    command = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(command)

    def read(self, body):
        return self.command.read_list('[[promise]]\nsays = "It holds."\n' + body, "the list")

    def test_the_files_that_tests_name_are_added_to_files(self):
        (one,) = self.read('tests = ["t/a.py::A", "t/a.py::B.test_x"]\nfiles = ["help/"]')
        self.assertEqual(one["files"], ["help", "t/a.py"])
        self.assertEqual(self.read('tests = ["t/a.py::A"]')[0]["files"], ["t/a.py"])
        self.assertEqual(self.read('command = "run"\nexpect = ["ok"]\nfiles = ["t"]')[0]["files"], ["t"])

    def test_a_malformed_promise_is_refused(self):
        command, tests = 'command = "run"\nexpect = ["ok"]\nfiles = ["t"]\n', 'tests = ["t/a.py::A"]\n'
        for body in (command.replace('["ok"]', '"ok"'), command.replace('["t"]', '"t"'), command.replace('["ok"]', "[]"), command.replace('"ok"', '" "'), command.replace('"run"', '["run"]'),
                     command.replace('files = ["t"]', ""), command.replace('expect = ["ok"]', ""), command + tests, tests + 'expect = ["ok"]', tests + 'file = ["t"]',
                     'tests = "t/a.py::A"', 'tests = ["t/a.py"]', 'tests = ["::A"]', 'tests = [1]', "tests = []", 'files = ["t"]'):
            with self.subTest(body), self.assertRaises(self.command.CannotRun):
                self.read(body)
        for text in ("", "promise = []", 'promise = "x"', "promise = [1]", "not toml"):
            with self.subTest(text), self.assertRaises(self.command.CannotRun):
                self.command.read_list(text, "the list")


if __name__ == "__main__":
    unittest.main()
