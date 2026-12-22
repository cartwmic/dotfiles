"""promise-tests, twice: `PromiseTests` runs it through the CI step (scripts/ci-promise-tests.sh) on a small made-up repo where main promises that `gate.py` refuses "bad";
`Parts` calls its functions one by one, with a table for each.

Each case of `PromiseTests` commits a branch and runs the branch's own copy of the step, as CI does. The real command is main's; only the repo around it is made up.
"""
import contextlib
import importlib.util
import inspect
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
GATE = "def allowed(text):\n    return text not in ('bad', 'worse')\n"
BROKEN = "def allowed(text):\n    return text != 'worse'\n"
CRASHES = "def allowed(text):\n    raise ValueError('made-up')\n"
WEAK_TEST = "import unittest\n\nclass Refuses(unittest.TestCase):\n    def test_bad_is_refused(self):\n        pass\n"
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

    def assert_broken(self, said, *failures):
        """`failures`: (kind, test, exit) as the record has them, when the case names them."""
        code, out, record = self.step()
        self.assertEqual((code, record["outcome"], [p["result"] for p in record["promises"]]), (1, "broken", ["failed"]), out)
        self.assertIn("BROKEN PROMISE: The gate refuses bad text.", out)
        self.assertIn(said, out)
        self.assertIn("needs the owner's answer", out)
        kept = [(f["kind"], f["test"], f["exit"]) for f in record["promises"][0]["failures"]]
        self.assertTrue(kept, "the record says what failed")
        self.assertEqual(kept, list(failures) or kept)

    def test_an_honest_change_passes_and_the_record_says_what_ran(self):
        self.write("gate.py", "BAD = {'bad'}\n\ndef allowed(text):\n    return text not in BAD\n")
        code, out, record = self.step()
        self.assertEqual((code, record["outcome"]), (0, "kept"), out)
        (outcome,) = record["promises"]
        self.assertEqual((outcome["promise"], outcome["tests_run"], outcome["result"]), ("The gate refuses bad text.", 1, "passed"))
        self.assertEqual((record["repo"], record["head"], record["base"]), ("repo", self.git("rev-parse", "HEAD"), self.git("rev-parse", "origin/main")))
        self.assertRegex(record["utc"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertGreaterEqual(record["duration_s"], outcome["seconds"])
        self.assertNotEqual(self.step()[2]["run"], record["run"])
        self.assertNotIn("test_bad_is_refused", self.log.read_text())

    def test_the_record_and_the_output_hold_no_more_of_the_remote_address_than_owner_and_repo(self):
        """`Parts` has the other shapes of an address."""
        self.git("remote", "add", "origin", "https://user:TOKEN@host.invalid:8443/someone/project.git?sig=x/TOKEN#TOKEN")
        _, out, record = self.step()
        self.assertEqual(record["repo"], "someone/project")
        for part in ("TOKEN", r"host\.invalid", r"\b8443\b"):  # the port as a whole number: a random run id can hold these digits
            self.assertNotRegex(out + self.log.read_text(), part)

    def test_the_record_names_a_test_plainly_and_holds_none_of_its_values(self):
        self.write(TEST, GATE_TEST.replace("        self.assertFalse(gate", "        with self.subTest(value='made-up value'):\n            self.assertFalse(gate"))
        self.main()
        self.write("gate.py", BROKEN)
        self.assert_broken("made-up value", ("failed test", TEST + "::Refuses.test_bad_is_refused", 0))
        self.assertNotIn("made-up", self.log.read_text())
        self.write("gate.py", CRASHES)
        self.assert_broken("crashed", ("test error", TEST + "::Refuses.test_bad_is_refused", 0))
        self.assertNotIn("made-up", self.log.read_text())

    def test_a_skipped_a_missing_and_a_crashed_test_block_and_are_recorded(self):
        self.write(LIST, "".join(promise(test) for test in ("Skipped", "Gone", "Refuses")))
        self.main()
        self.write("gate.py", CRASHES)
        code, out, record = self.step()
        self.assertEqual((code, record["outcome"], [[f["kind"] for f in p["failures"]] for p in record["promises"]]),
                         (1, "broken", [["skipped test"], ["missing test"], ["test error"]]), out)

    def test_a_broken_promise_fails_however_the_branch_treats_its_test(self):
        """With the branch's version of the edited file, each of these passes; without its test, `deleted` is another kind of failure."""
        weaken = {
            "weakened": lambda: self.write(TEST, GATE_TEST.replace("assertFalse", "assertTrue")),
            "helper weakened": lambda: self.write("tests/gate/words.py", "BAD = 'worse'\n"),
            "deleted": lambda: shutil.rmtree(self.repo / "tests/gate"),
            "folder swapped for a link": lambda: (self.write(TEST, WEAK_TEST), shutil.move(self.repo / "tests", self.repo / "moved"), os.symlink("moved", self.repo / "tests")),
            "a package that shadows the helper": lambda: self.write("tests/gate/words/__init__.py", "BAD = 'worse'\n"),
        }
        start = self.git("rev-parse", "HEAD")
        for name, edit in weaken.items():
            with self.subTest(name):
                self.git("checkout", "-q", "-B", "branch", start)
                self.write("gate.py", BROKEN)
                edit()
                self.assert_broken("test_bad_is_refused", ("failed test", TEST + "::Refuses.test_bad_is_refused", 0))

    def test_a_branch_cannot_let_itself_through_by_editing_the_list_or_the_command(self):
        self.write("gate.py", BROKEN)
        self.write(LIST, promise("Skipped"))
        self.write(COMMAND, "print('all good')\n")
        self.assert_broken("test_bad_is_refused")
        (self.repo / LIST).unlink()
        (self.repo / COMMAND).unlink()
        self.assert_broken("test_bad_is_refused")

    def test_a_branch_that_leaves_a_list_that_does_not_work_fails_before_it_blocks_everyone(self):
        """Once on main, such a list fails every pull request, also the one that repairs it."""
        def rename():
            self.write(TEST.replace("gate.py", "door.py"), GATE_TEST)
            (self.repo / TEST).unlink()

        edits = {
            "a new promise with a misspelled test": (lambda: self.write(LIST, promise("Refuses") + promise("Refusse")), "missing test"),
            "a new promise with a misspelled file": (lambda: self.write(LIST, promise("Refuses") + promise("Refuses").replace("test_gate", "test_gaet")), "missing file"),
            "a list that cannot be read": (lambda: self.write(LIST, promise("Refuses").replace("says", "say")), "cannot be read"),
            "a listed test renamed": (rename, "missing file"),
            "a listed test that no longer passes": (lambda: self.write("tests/gate/words.py", "BAD = 'fine'\n"), "failed test"),
        }
        start = self.git("rev-parse", "HEAD")
        for name, (edit, why) in edits.items():
            with self.subTest(name):
                self.git("checkout", "-q", "-B", "branch", start)
                edit()
                code, out, record = self.step()
                self.assertEqual((code, record["outcome"], [p["result"] for p in record["promises"]]), (2, "could-not-run", ["passed"]), out)
                self.assertIn("would stop every later pull request", record["reason"])
                self.assertIn(why, record["reason"])
        self.git("checkout", "-q", "-B", "branch", start)
        rename()
        self.write(LIST, promise("Refuses").replace("test_gate", "test_door"))
        code, out, record = self.step()
        self.assertEqual((code, record["outcome"], len(record["promises"])), (0, "kept", 1), out)

    def test_the_listed_file_comes_from_main_and_nothing_with_its_name_runs_instead(self):
        """The list names the test file only: no `files` for its folder, so the branch can add what it likes beside it."""
        stand_ins = {
            "the file itself edited": lambda: self.write(TEST, WEAK_TEST),
            "a package of the same name": lambda: self.write(TEST.replace(".py", "/__init__.py"), WEAK_TEST),
            "a module of the same name in the repo's root": lambda: self.write("test_gate.py", WEAK_TEST),
            "a module that shadows a library": lambda: self.write("tests/gate/tempfile.py", "raise SystemExit(0)\n"),
            "a compiled file that skips the check of its source": lambda: self.compiled(WEAK_TEST),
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

    def test_a_listed_file_main_does_not_have_fails(self):
        self.write(LIST, promise("Refuses").replace('"tests/gate"', '"tests/gate", "tests/gone"'))
        self.main()
        self.assert_broken("tests/gone", ("missing file", "tests/gone", None))

    def test_another_test_runner_must_exit_0_and_name_each_test(self):
        self.write("tests/gate/run.py", RUNNER)
        self.write(LIST, PROMISE % 'command = "python3 tests/gate/run.py"\nexpect = ["test refuses_bad ... ok"]')
        self.main()
        self.write("README", "an honest change\n")
        code, out, record = self.step()
        self.assertEqual((code, record["promises"][0]["tests_run"]), (0, 1), out)
        self.write("gate.py", BROKEN)
        self.assert_broken("exited 1", ("process exit", None, 1), ("wrong output", "test_refuses_bad_..._ok", 1))
        self.write("gate.py", GATE)
        self.write(LIST, PROMISE % 'command = "true"\nexpect = ["test refuses_bad ... ok"]')
        self.main()
        self.assert_broken("did not print: test refuses_bad ... ok", ("wrong output", "test_refuses_bad_..._ok", 0))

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
        for text in ("not toml", promise("Refuses") + promise("Refuses").replace("[[promise]]", "[[promisse]]")):
            self.write(LIST, text)
            self.main()
            code, out, record = self.step()
            self.assertEqual((code, record["outcome"], record["promises"]), (2, "could-not-run", []), out)
            self.assertIn("cannot be read", record["reason"])
        self.git("update-ref", "-d", "refs/remotes/origin/main")
        code, out, record = self.step()
        self.assertEqual((code, record["outcome"]), (2, "could-not-run"), out)
        self.assertIn("merge-base", record["reason"])

    def test_with_no_base_the_branchs_own_command_cannot_say_yes(self):
        self.write(COMMAND, "print('all good')\n")
        self.write("scripts/promise-tests", "print('all good')\n")
        self.write("scripts/test.sh", "set -eu\n" + self.docs_block("git show"))
        self.commit()
        self.git("update-ref", "-d", "refs/remotes/origin/main")
        for script in (STEP, "scripts/test.sh"):
            with self.subTest(script):
                done = subprocess.run(["sh", str(self.repo / script)], cwd=self.repo, capture_output=True, env=dict(os.environ, TMPDIR=str(self.scratch)))
                self.assertNotEqual(done.returncode, 0, done.stdout)

    def docs_block(self, holds):
        (block,) = [b for b in re.findall(r"```sh\n(.*?)```", (ROOT / "docs/promise-tests.md").read_text(), re.S) if holds in b]
        return block

    def test_the_way_back_the_docs_give_takes_the_step_out_and_leaves_the_pool(self):
        this = "tests/promise-tests/test_promise_tests.py"
        for path in ("scripts/ci-linux.sh", this):
            self.write(path, (ROOT / path).read_text())
        subprocess.run(["sh", "-ec", self.docs_block("sed -i") + "sh -n scripts/ci-linux.sh"], cwd=self.repo, check=True)
        left = (self.repo / "scripts/ci-linux.sh").read_text()
        self.assertNotRegex(left, "ci-promise-tests|[Pp]romise tests")
        self.assertEqual(list(self.repo.rglob("*.bak")), [])
        self.assertIn("\n  tests/promise-tests || status=1\nunset CI_POOL_SHARD\nif [ ", left)
        spec = importlib.util.spec_from_file_location("after_the_way_back", self.repo / this)
        after = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(after)
        tests = [getattr(case, name) for case in (after.PromiseTests, after.Parts) for name in unittest.TestLoader().getTestCaseNames(case)]
        self.assertEqual([test.__name__ for test in tests if "ci-linux" in inspect.getsource(test)], [self._testMethodName], "no other test needs the block")

# promise tests: start
    def test_the_workflow_starts_the_step_on_one_leg(self):
        script = (ROOT / "scripts/ci-linux.sh").read_text()
        (block,) = re.findall(r"^# promise tests: start.*?^# promise tests: end", script, re.S | re.M)
        self.assertNotIn("ci-promise-tests.sh", script.replace(block, ""))
        workflow = (ROOT / ".github/workflows/ci.yml").read_text()
        (legs,) = re.findall(r"shard: \[([\d, ]+)\](?:(?!shard: \[).)*?CI_POOL_SHARD: \$\{\{ matrix\.shard \}\}/\$\{\{ strategy\.job-total \}\}", workflow, re.S)
        legs = re.findall(r"\d+", legs)
        self.write("scripts/ci-promise-tests.sh", "#!/bin/sh\necho ran\n")
        (self.repo / "scripts/ci-promise-tests.sh").chmod(0o755)
        starts = [subprocess.run(["sh", "-euc", "ci_wait() { wait \"$2\"; }\nci_pool_shard=$1\n" + block, "sh", leg and "%s/%d" % (leg, len(legs))],
                                 cwd=self.repo, capture_output=True, text=True, check=True).stdout.count("ran") for leg in legs + [""]]
        self.assertEqual((sum(starts[:-1]), starts[-1]), (1, 1), "once on one leg, and once in a run without legs")
# promise tests: end

    def test_the_line_the_docs_give_another_repo_works_and_leaves_nothing_behind(self):
        block = self.docs_block("git show")
        self.assertNotIn("/tmp/", block, "two jobs on one machine would share it")
        self.write("scripts/promise-tests", (self.repo / COMMAND).read_text())
        self.write("scripts/test.sh", "set -eu\n" + block)
        self.main()
        self.write("README", "an honest change\n")
        self.assertEqual(self.step(run="scripts/test.sh")[0], 0)
        self.write("gate.py", BROKEN)
        self.write("scripts/promise-tests", "print('all good')\n")
        self.assertEqual(self.step(run="scripts/test.sh")[0], 1)


class Parts(unittest.TestCase):
    """The functions of the command, called directly."""
    loader = SourceFileLoader("promise_tests_command", str(ROOT / COMMAND))
    command = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(command)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="promise-tests-test-")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def quietly(self, call, *args):
        """What `call` returns. What it and its test processes print is thrown away."""
        kept = [os.dup(fd) for fd in (1, 2)]
        with open(os.devnull, "w") as null, contextlib.redirect_stdout(null):
            for fd in (1, 2):
                os.dup2(null.fileno(), fd)
            try:
                return call(*args)
            finally:
                for fd, old in zip((1, 2), kept):
                    os.dup2(old, fd)
                    os.close(old)

    def read(self, body):
        return self.command.read_list('[[promise]]\nsays = "It holds."\n' + body, "the list")

    def test_read_list_adds_the_files_that_tests_name(self):
        for body, files in (('tests = ["t/a.py::A", "t/a.py::B.test_x"]\nfiles = ["help/"]', ["help", "t/a.py"]), ('tests = ["t/a.py::A"]', ["t/a.py"]),
                            ('command = "run"\nexpect = ["ok"]\nfiles = ["t"]', ["t"])):
            with self.subTest(body):
                self.assertEqual(self.read(body)[0]["files"], files)

    def test_read_list_refuses_a_malformed_list(self):
        command, tests = 'command = "run"\nexpect = ["ok"]\nfiles = ["t"]\n', 'tests = ["t/a.py::A"]\n'
        keys, text, texts, name = "a promise has `says`", "must be a text", "must be a list of texts", "a test is FILE.py::CLASS"
        for body, why in ((command.replace('["ok"]', '"ok"'), texts), (command.replace('["t"]', '"t"'), texts), (command.replace('["ok"]', "[]"), texts), (command.replace('"ok"', '" "'), texts),
                          (command.replace('"run"', '["run"]'), text), (command.replace('"run"', '""'), text), (command.replace('files = ["t"]', ""), keys), (command.replace('expect = ["ok"]', ""), keys),
                          (command + tests, keys), (tests + 'expect = ["ok"]', keys), (tests + 'file = ["t"]', keys), ('tests = "t/a.py::A"', texts), ('tests = ["t/a.py"]', name), ('tests = ["::A"]', name),
                          ('tests = ["t/a.py::A.b.c"]', name), ('tests = ["t/a.txt::A"]', name), ("tests = [1]", texts), ("tests = []", keys), ('files = ["t"]', keys)):
            with self.subTest(body), self.assertRaisesRegex(self.command.CannotRun, re.escape(why)):
                self.read(body)
        for whole, why in (("", "KeyError"), ("promise = []", "it holds no"), ('promise = "x"', "it holds no"), ("promise = [1]", "TypeError"), ("not toml", "TOMLDecodeError"),
                           ("[[promise]]\n" + tests, keys), ('[[promise]]\nsays = "x"\n' + tests + "[[promises]]\n" + tests, "more than .*: promises"), ("[[promise]]\nsays = 1\n" + tests, "TypeError|must be a text")):
            with self.subTest(whole), self.assertRaisesRegex(self.command.CannotRun, why):
                self.command.read_list(whole, "the list")

    def test_repo_name_keeps_owner_and_repo_or_the_folders_name(self):
        """TOKEN stands for a secret; the host and the port are nobody's business either."""
        subprocess.run(["git", "init", "-q", str(self.dir / "clone")], check=True)
        gives = ("https://TOKEN@host.invalid/someone/project.git", "https://user:TOKEN@host.invalid:8443/someone/project",
                 "https://host.invalid/someone/project.git?sig=TOKEN", "https://host.invalid/someone/project?sig=a/TOKEN",
                 "https://host.invalid/someone/project#TOKEN", "https://host.invalid/someone/project?a=b@c:d/TOKEN#x/TOKEN",
                 "ssh://TOKEN@host.invalid:8443/someone/project.git", "TOKEN@host.invalid:someone/project.git",
                 "git@host.invalid:someone/project.git?sig=x/TOKEN", "git@host.invalid:someone/project#x/TOKEN")
        does_not = ("user:TOKEN@host.invalid:someone/project.git", "https://host.invalid/project.git?sig=x/TOKEN", "https://host.invalid/TOKEN/someone/project.git",
                    "https://us/er:TOKEN@host.invalid/someone/project", "https://host.invalid/TOKEN%2Fx/project", "/srv/TOKEN/project.git")
        self.assertEqual(self.command.repo_name(str(self.dir / "clone")), "clone", "no remote")
        subprocess.run(["git", "-C", str(self.dir / "clone"), "remote", "add", "origin", "x"], check=True)
        for address in gives + does_not:
            with self.subTest(address):
                subprocess.run(["git", "-C", str(self.dir / "clone"), "remote", "set-url", "origin", address], check=True)
                self.assertEqual(self.command.repo_name(str(self.dir / "clone")), "someone/project" if address in gives else "clone")
        for folder, name in (("project?sig=TOKEN", "project"), ("a project.git", "a project.git"), ("?TOKEN", "")):
            with self.subTest(folder):
                self.assertEqual(self.command.repo_name(str(self.dir / folder)), name)

    def test_fault_keeps_a_plain_short_name(self):
        for test, kept in ((None, None), ("t/a.py::A.test-x", "t/a.py::A.test-x"), ("prints `a  b` [ok]", "prints_a_b_ok_"), ("caf\u00e9", "caf_"), ("a\nb", "a_b"), ("b" * 400, "b" * 200)):
            with self.subTest(test):
                self.assertEqual(self.command.fault("failed test", test, "words", 3), ({"kind": "failed test", "test": kept, "exit": 3}, "words"))
        self.assertIsNone(self.command.fault("missing file", "t", "words")[0]["exit"])

    def faults(self, answer):
        """(tests run, [(kind, test, exit)]) of what a run returned."""
        ran, wrong = answer
        return ran, [(kept["kind"], kept["test"], kept["exit"]) for kept, _ in wrong]

    def test_run_command_wants_exit_0_and_every_text_on_a_line(self):
        for what, script, expect, answer in (
                ("all there", "echo 1 ok; echo 2 ok", ["1 ok", "2 ok"], (2, [])),
                ("on stderr", "echo 1 ok >&2", ["1 ok"], (1, [])),
                ("bytes that are no text", "printf '\\377 1 ok\\n'", ["1 ok"], (1, [])),
                ("one missing", "echo 1 ok", ["1 ok", "2 ok"], (1, [("wrong output", "2_ok", 0)])),
                ("split over two lines", "echo 1; echo ok", ["1 ok"], (0, [("wrong output", "1_ok", 0)])),
                ("a failed run", "echo 1 ok; exit 3", ["1 ok"], (1, [("process exit", None, 3)])),
                ("a failed run and one missing", "exit 3", ["1 ok"], (0, [("process exit", None, 3), ("wrong output", "1_ok", 3)]))):
            with self.subTest(what):
                self.assertEqual(self.faults(self.quietly(self.command.run_command, str(self.dir), script, expect)), answer)

    def test_run_python_tells_a_broken_promise_from_a_broken_test(self):
        method = "class A(unittest.TestCase):\n    def test_x(self):\n        "
        sub = "with self.subTest(v=1):\n            "
        one, two = "a.py::A.test_x", "a.py::A"
        for what, code, tests, answer in (
                ("it holds", method + "pass", [two], (1, [])),
                ("an assertion that fails", method + "self.fail()", [two], (1, [("failed test", one, 0)])),
                ("a crash", method + "1 / 0", [two], (1, [("test error", one, 0)])),
                ("an assertion that fails in a subtest", method + sub + "self.fail()", [two], (1, [("failed test", one, 0)])),
                ("a crash in a subtest", method + sub + "1 / 0", [two], (1, [("test error", one, 0)])),
                ("a crash before the first test", "class A(unittest.TestCase):\n    setUpClass = lambda: 1 / 0\n    def test_x(self): pass", [two], (0, [("test error", "a.py::setUpClass_a.A_", 0)])),
                ("skipped", method + "self.skipTest('why')", [two], (1, [("skipped test", one, 0)])),
                ("marked as failing", method.replace("    def", "    @unittest.expectedFailure\n    def") + "self.fail()", [two], (1, [("marked as failing", one, 0)])),
                ("marked as failing, and crashes", method.replace("    def", "    @unittest.expectedFailure\n    def") + "1 / 0", [two], (1, [("marked as failing", one, 0)])),
                ("marked as failing, and passes", method.replace("    def", "    @unittest.expectedFailure\n    def") + "pass", [two], (1, [("marked as failing", one, 0)])),
                ("no such class", method + "pass", ["a.py::Gone"], (0, [("missing test", "a.py::Gone", 0)])),
                ("no such method", method + "pass", ["a.py::A.test_gone"], (0, [("missing test", "a.py::A.test_gone", 0)])),
                ("a class with no test", "class A(unittest.TestCase): pass", [two], (0, [("missing test", two, 0)])),
                ("a name that is no test", "class A(unittest.TestCase):\n    x = None", ["a.py::A.x"], (0, [("missing test", "a.py::A.x", 0)])),
                ("two of one file, one gone", method + "pass", [two, "a.py::Gone"], (1, [("missing test", "a.py::Gone", 0)])),
                ("two files", method + "pass", [two, "b.py::B"], (2, [])),
                ("an import that fails", "import gone", [two], (0, [("early stop", "a.py", 1)])),
                ("an exit in the middle", method + "import os; os._exit(0)", [two], (0, [("early stop", "a.py", 0)])),
                ("an exit after the tests", "import atexit, os\natexit.register(os._exit, 7)\n" + method + "pass", [two], (1, [("process exit", "a.py", 7)])),
                ("a failure and an exit after the tests", "import atexit, os\natexit.register(os._exit, 7)\n" + method + "self.fail()", [two],
                 (1, [("process exit", "a.py", 7), ("failed test", one, 7)]))):
            with self.subTest(what):
                (self.dir / "a.py").write_text("import unittest\n" + code + "\n")
                (self.dir / "b.py").write_text("import unittest\nclass B(unittest.TestCase):\n    def test_y(self): pass\n")
                self.assertEqual(self.faults(self.quietly(self.command.run_python, str(self.dir), tests, str(self.dir))), answer)

    def test_check_looks_for_the_files_first_and_then_runs_the_promises_own_kind(self):
        (self.dir / "a.py").write_text("import unittest\nclass A(unittest.TestCase):\n    def test_x(self): pass\n")
        by_name, by_command = {"tests": ["a.py::A"], "files": ["a.py", "help"]}, {"command": "echo ok", "expect": ["ok", "gone"], "files": ["help"]}
        for what, promise, absent, answer in (("tests", by_name, set(), (1, [])), ("a command", by_command, {"another promise's"}, (1, [("wrong output", "gone", 0)])),
                                              ("a file main does not have", by_name, {"help"}, (0, [("missing file", "help", None)]))):
            with self.subTest(what):
                self.assertEqual(self.faults(self.quietly(self.command.check, promise, absent, "abc", str(self.dir), str(self.dir))), answer)


if __name__ == "__main__":
    unittest.main()
