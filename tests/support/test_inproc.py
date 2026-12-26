"""inproc.run_script gives what a started process gives, for the cases the suites that use it rely on."""
import os
import signal
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import inproc  # noqa: E402

SCRIPT = '''import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import helper_mod
data = sys.stdin.read()
print("argv", sys.argv[1:], "stdin", repr(data), "mode", os.environ.get("MODE"), "name", __name__)
print("note", helper_mod.NOTE, file=sys.stderr)
helper_mod.NOTE += "!"
if "boom" in sys.argv: raise ValueError("boom")
if "word" in sys.argv: sys.exit("a word")
sys.exit(7 if "seven" in sys.argv else None)
'''


class InprocTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        (self.dir / "tool.py").write_text(SCRIPT)
        (self.dir / "helper_mod.py").write_text("NOTE = 'fresh'\n")
        self.script = self.dir / "tool.py"
        self.env = {**os.environ, "MODE": "m"}

    def real(self, *args, input=""):
        return subprocess.run([sys.executable, "-I", str(self.script), *args], input=input, capture_output=True, text=True, env=self.env)

    def same(self, *args, input=""):
        a, b = self.real(*args, input=input), inproc.run_script(self.script, *args, input=input, env=self.env)
        self.assertEqual((a.returncode, a.stdout, a.stderr.splitlines()[:1]), (b.returncode, b.stdout, b.stderr.splitlines()[:1]), (a, b))
        return b

    def test_exit_codes_streams_and_arguments_match_a_started_process(self):
        self.same("x", "y", input="hello\nthere")
        self.assertEqual(self.same("seven").returncode, 7)
        self.assertEqual(self.same("word").returncode, 1)
        self.assertEqual(self.same("boom").returncode, 1)
        self.assertIn("ValueError: boom", inproc.run_script(self.script, "boom", env=self.env).stderr)

    def test_each_call_starts_clean_and_leaves_this_process_as_it_was(self):
        path, argv, env, cwd, modules = list(sys.path), list(sys.argv), dict(os.environ), os.getcwd(), set(sys.modules)
        first = inproc.run_script(self.script, env=self.env)
        second = inproc.run_script(self.script, env=self.env)
        self.assertEqual(first.stderr, "note fresh\n")
        self.assertEqual(second.stderr, "note fresh\n", "a helper the script imported is imported again, not kept from the last call")
        self.assertEqual((sys.path, sys.argv, dict(os.environ), os.getcwd(), set(sys.modules)), (path, argv, env, cwd, modules))

    def test_the_same_text_at_another_path_reports_that_path_and_a_changed_helper_runs_its_new_text(self):
        """Code is compiled once per text (as a real install reads its .pyc): a copy in another folder still names its own files in a
        traceback, as a start there does, for the script and for the helper it imports; a helper rewritten between calls runs its new text."""
        helper = "NOTE = 'fresh'\ndef fail():\n    raise KeyError('in helper')\n"
        script = SCRIPT.replace('if "boom" in sys.argv:', 'if "deep" in sys.argv: helper_mod.fail()\nif "boom" in sys.argv:')
        frames = lambda text: [line.strip() for line in text.splitlines() if line.strip().startswith('File "') and "inproc.py" not in line]
        runs = []
        for name in ("a", "b"):
            d = self.dir / name
            d.mkdir()
            (d / "tool.py").write_text(script)
            (d / "helper_mod.py").write_text(helper)
            self.script = d / "tool.py"
            real, got = self.real("deep"), inproc.run_script(self.script, "deep", env=self.env)
            self.assertEqual(got.returncode, 1)
            self.assertEqual(frames(got.stderr), frames(real.stderr), (real.stderr, got.stderr))
            runs.append(frames(got.stderr))
        self.assertEqual([len(r) for r in runs], [2, 2], runs)
        self.assertTrue(all(str(self.dir / "b") in line for line in runs[1]), runs[1])
        (self.dir / "b" / "helper_mod.py").write_text(helper.replace("'fresh'", "'changed'"))
        self.assertEqual(inproc.run_script(self.script, env=self.env).stderr, "note changed\n")

    def test_the_environment_given_is_the_whole_environment(self):
        out = inproc.run_script(self.script, env={"PATH": os.environ["PATH"]})
        self.assertIn("mode None", out.stdout)

    def test_cwd_is_changed_for_the_call_only(self):
        (self.dir / "where.py").write_text("import os; print(os.getcwd())\n")
        here = os.getcwd()
        sub = self.dir / "sub"
        sub.mkdir()
        self.assertEqual(inproc.run_script(self.dir / "where.py", cwd=sub).stdout.strip(), str(sub.resolve()))
        self.assertEqual(os.getcwd(), here)
        (self.dir / "move.py").write_text("import os; os.chdir(%r); print(os.getcwd())\n" % str(sub))
        self.assertEqual(inproc.run_script(self.dir / "move.py").stdout.strip(), str(sub.resolve()))
        self.assertEqual(os.getcwd(), here)

    def test_a_timeout_ends_a_call_that_never_ends_in_either_form_and_the_script_cannot_catch_it(self):
        marker = self.dir / "timeout-atexit.log"
        (self.dir / "forever.py").write_text(
            "import atexit, os\n"
            "atexit.register(lambda: open(os.environ['MARKER'], 'w').write('ran'))\n"
            "while True:\n"
            "    try:\n"
            "        sum(range(1000))\n"
            "    except Exception:\n"
            "        pass\n"
        )
        command = "forever-" + self.id()
        path, cwd, env = list(sys.path), os.getcwd(), dict(os.environ)
        for form in ("real start", "in process"):
            # real-clock: exercise the real in-process alarm that interrupts an unresponsive call
            with self.assertRaises(subprocess.TimeoutExpired, msg=form):
                inproc.run(self.dir / "forever.py", command=command, env={**os.environ, "MARKER": str(marker)}, timeout=0.5)
            self.assertFalse(marker.exists(), form)
        self.assertEqual((sys.path, os.getcwd(), dict(os.environ)), (path, cwd, env))
        for form in ("real start", "in process"):
            self.assertEqual(inproc.run(self.script, "seven", env=self.env, timeout=5).returncode, 7, "a call that ends in time is untouched: " + form)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0), "no alarm is left running after the call")

    def test_run_starts_a_command_for_real_once_even_when_it_has_several_copies(self):
        shown = "import sys; print('in process' if 'inproc' in sys.modules else 'real start')\n"
        copies = []
        for name in ("one", "two", "three"):
            (self.dir / name).mkdir()
            (self.dir / name / "cmd.py").write_text(shown)
            copies.append(self.dir / name / "cmd.py")
        seen = [inproc.run(c, command="cmd-under-test-" + self.id()).stdout.strip() for c in copies]
        self.assertEqual(seen, ["real start", "in process", "in process"])
        by_path = [inproc.run(c).stdout.strip() for c in copies]
        self.assertEqual(by_path, ["real start"] * 3, "without `command`, each path is its own command")

    def test_not_isolated_imports_the_scripts_own_folder_and_hides_the_tests_modules_in_both_forms(self):
        """`isolated=False` is `python script`: a module beside the script imports without the script touching sys.path, a module of
        the test's own does not (as a started python would not see it), and both forms give the same."""
        (self.dir / "plain.py").write_text("import helper_mod\nprint(helper_mod.NOTE)\n"
                                           "try:\n    import test_inproc\nexcept ImportError:\n    print('no test module')\n")
        real = subprocess.run([sys.executable, str(self.dir / "plain.py")], capture_output=True, text=True, env=self.env)
        self.assertEqual(real.stdout, "fresh\nno test module\n", real.stderr)
        forms = [inproc.run(self.dir / "plain.py", env=self.env, isolated=False, command="plain-" + self.id()) for _ in range(2)]
        self.assertEqual([(f.returncode, f.stdout, f.stderr) for f in forms], [(0, real.stdout, "")] * 2, forms)
        self.assertEqual(forms[0].args[1], str(self.dir / "plain.py"), "the real start has no -I")
        isolated = inproc.run_script(self.dir / "plain.py", env=self.env)
        self.assertIn("ModuleNotFoundError", isolated.stderr, "isolated stays -I: the script's folder is not on sys.path")


    def test_an_alarm_the_script_leaves_set_does_not_stay_in_this_process(self):
        (self.dir / "alarm.py").write_text("import signal\nsignal.signal(signal.SIGALRM, lambda *_: None)\nsignal.setitimer(signal.ITIMER_REAL, 600)\nprint('set')\n")
        before = signal.getsignal(signal.SIGALRM), signal.getitimer(signal.ITIMER_REAL)
        self.assertEqual(inproc.run_script(self.dir / "alarm.py").stdout, "set\n")
        self.assertEqual((signal.getsignal(signal.SIGALRM), signal.getitimer(signal.ITIMER_REAL)), before)

    def test_atexit_handlers_run_inside_the_call_environment_and_never_leak_to_this_process(self):
        """A hook that registers atexit (such as guard_deadline.note_if_slow) runs at the end of its own simulated call with its own
        scratch environment, honors atexit.unregister, and never fires again when the parent test process exits with the real HOME."""
        log = self.dir / "atexit.log"
        script = self.dir / "hooks_exit.py"
        script.write_text(
            "import atexit, os\n"
            "def dropped():\n"
            "    open(os.environ['LOG'], 'a').write('dropped\\n')\n"
            "def first():\n"
            "    open(os.environ['LOG'], 'a').write('first:' + os.environ.get('WHO', '') + '\\n')\n"
            "    print('atexit-first')\n"
            "def second():\n"
            "    open(os.environ['LOG'], 'a').write('second:' + os.environ.get('WHO', '') + '\\n')\n"
            "atexit.register(first)\n"
            "atexit.register(dropped)\n"
            "atexit.register(second)\n"
            "atexit.unregister(dropped)\n"
            "print('body')\n"
        )
        parent = subprocess.run(
            [sys.executable, "-c",
             "import sys; sys.path.insert(0, %r); import inproc; "
             "r = inproc.run_script(%r, env={'LOG': %r, 'WHO': 'scratch'}); "
             "print(repr(r.stdout))" % (str(Path(__file__).resolve().parent), str(script), str(log))],
            capture_output=True, text=True, env={**os.environ, "LOG": str(log), "WHO": "real-parent"}, timeout=30,
        )
        self.assertEqual(parent.returncode, 0, parent.stderr)
        self.assertEqual(parent.stdout.strip(), repr("body\natexit-first\n"))
        self.assertEqual(log.read_text().splitlines(), ["second:scratch", "first:scratch"])

    def test_no_bytecode_is_python_dash_b_in_both_forms_and_the_flag_is_put_back(self):
        """`bytecode=False` is `python -B`: a module the script imports leaves no .pyc in either form, and this process's own flag is as it was."""
        (self.dir / "nob.py").write_text("import sys, helper_mod\nprint(sys.dont_write_bytecode, helper_mod.NOTE)\n")
        env = {k: v for k, v in self.env.items() if k not in ("PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX")}
        before = sys.dont_write_bytecode
        forms = [inproc.run(self.dir / "nob.py", env=env, isolated=False, bytecode=False, command="nob-" + self.id()) for _ in range(2)]
        self.assertEqual([(f.returncode, f.stdout) for f in forms], [(0, "True fresh\n")] * 2, forms)
        self.assertIn("-B", forms[0].args, "the real start has -B")
        self.assertEqual(sys.dont_write_bytecode, before)
        self.assertEqual(list(self.dir.rglob("*.pyc")), [], "a .pyc was written under -B")

PARENT = r"""import os, subprocess, sys
here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, here)
import helper
print("parent helper", helper.NOTE)
py, kid, bin_ = sys.executable, os.path.join(here, "kid.py"), os.path.join(here, "bin")
env = dict(os.environ, FOO="foo-value")
def show(label, f):
    try:
        r = f()
        print(label, r.returncode, repr(r.stdout), repr(r.stderr))
    except subprocess.CalledProcessError as e:
        print(label, "raised", e.returncode, repr(e.output), repr(e.stderr))
show("path-shebang", lambda: subprocess.run(["fakegh", "api", "x y", "3"], capture_output=True, text=True, env=env))
show("python-I-input", lambda: subprocess.run([py, "-I", kid, "echo"], input="héllo\nthere", capture_output=True, text=True))
show("check-fails", lambda: subprocess.run([py, "-I", kid, "fail"], capture_output=True, text=True, check=True))
print("check_output", repr(subprocess.check_output(["python3", kid, "echo"], input="in", text=True)))
show("merged", lambda: subprocess.run([py, kid, "merge"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT))
show("bytes", lambda: subprocess.run([py, kid, "bytes"], capture_output=True))
show("text-crlf", lambda: subprocess.run([py, kid, "bytes"], capture_output=True, text=True, errors="replace"))
show("devnull", lambda: subprocess.run([py, kid, "echo"], input="gone", stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True))
show("cwd", lambda: subprocess.run([py, kid, "cwd"], capture_output=True, text=True, cwd=os.path.join(here, "sib")))
show("sibling-import", lambda: subprocess.run([py, os.path.join(here, "sib", "child.py")], capture_output=True, text=True))
show("string-exit", lambda: subprocess.run([py, kid, "word"], capture_output=True, text=True))
r = subprocess.run([py, kid, "boom"], capture_output=True, text=True)
print("exception", r.returncode, repr(r.stdout), repr(r.stderr.splitlines()[-1]))
show("nested", lambda: subprocess.run([py, kid, "nested"], capture_output=True, text=True, env=env))
show("sh-wrapper", lambda: subprocess.run(["wrapped", "echo"], input="via sh", capture_output=True, text=True, env=env))
show("argv0", lambda: subprocess.run(["fakegh", "argv0"], capture_output=True, text=True, env=env))
show("sleeper-real", lambda: subprocess.run([py, os.path.join(here, "sleeper.py")], capture_output=True, text=True))
show("stderr-inherited-real", lambda: subprocess.run([py, kid, "quiet"], stdout=subprocess.PIPE, text=True))
print("helper after", helper.NOTE)
"""

KID = r"""import os, subprocess, sys
def log():
    with open(os.environ["CHILD_LOG"], "a") as f:
        f.write(("inproc" if "inproc" in sys.modules else "real") + " " + os.path.basename(sys.argv[0]) + "\n")
log()
mode = sys.argv[1] if len(sys.argv) > 1 else ""
if mode == "echo":
    print(sys.stdin.read().upper())
elif mode == "fail":
    print("partial out"); print("it failed", file=sys.stderr); sys.exit(4)
elif mode == "merge":
    print("o1"); print("e1", file=sys.stderr); print("o2"); sys.stderr.write("e2 no newline"); print("o3")
elif mode == "bytes":
    sys.stdout.buffer.write(b"a\r\nb\rc\xff\n"); sys.stderr.buffer.write(b"err\r\n")
elif mode == "cwd":
    print(os.getcwd(), open("here.txt").read())
elif mode == "word":
    print("before"); sys.exit("a reason")
elif mode == "boom":
    print("before boom"); raise KeyError("boom")
elif mode == "nested":
    r = subprocess.run(["fakegh", "inner", "0"], capture_output=True, text=True)
    print("nested got", r.returncode, repr(r.stdout), repr(r.stderr))
elif mode == "quiet":
    print("only out")
"""

FAKEGH = r"""#!/usr/bin/env python3
import os, sys
with open(os.environ["CHILD_LOG"], "a") as f:
    f.write(("inproc" if "inproc" in sys.modules else "real") + " fakegh\n")
if sys.argv[1:] == ["argv0"]:
    print(os.path.basename(sys.argv[0]), sys.argv[0] == os.path.join(os.path.dirname(sys.argv[0]), "fakegh")); sys.exit(0)
print("gh", sys.argv[1:-1], "FOO=" + os.environ.get("FOO", "-"), "name=" + __name__)
print("gh err line", file=sys.stderr)
sys.exit(int(sys.argv[-1]))
"""


class ChildrenTest(unittest.TestCase):
    """A Python program an in-process script starts with subprocess.run runs in process and gives what the started program gives."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = self.dir = Path(tmp.name).resolve()
        (d / "bin").mkdir()
        (d / "sib").mkdir()
        (d / "parent.py").write_text(PARENT)
        (d / "helper.py").write_text("NOTE = 'parent'\n")
        (d / "kid.py").write_text(KID)
        (d / "sib" / "helper.py").write_text("NOTE = 'sibling'\n")
        (d / "sib" / "here.txt").write_text("sib file")
        (d / "sib" / "child.py").write_text("import helper, sys\nprint('child helper', helper.NOTE)\n")
        # real-clock: zero-duration call identifies a sleeping child for process isolation
        (d / "sleeper.py").write_text("import time\ntime.sleep(0)\nprint('slept')\n")
        (d / "bin" / "fakegh").write_text(FAKEGH)
        (d / "bin" / "wrapped").write_text('#!/bin/sh\nexec python3 "%s" "$@"\n' % (d / "kid.py"))
        (d / "bin" / "python3").symlink_to(sys.executable)   # `python3` on PATH is this interpreter, as in the test pods
        for f in ("fakegh", "wrapped"):
            (d / "bin" / f).chmod(0o755)
        self.env = {**os.environ, "PATH": "%s:%s" % (d / "bin", os.environ["PATH"])}

    def transcript(self, in_process):
        log = self.dir / ("log-%s" % in_process)
        env = dict(self.env, CHILD_LOG=str(log), INPROC_CHILDREN="1")   # on whatever the test run says: this test is the contract
        if in_process:   # every child's first real start is behind it: each call below is the in-process one
            for f in ("kid.py", "bin/fakegh", "sib/child.py", "sleeper.py"):
                inproc._STARTED.add("child:" + inproc._digest(self.dir / f))
            r = inproc.run_script(self.dir / "parent.py", env=env)
        else:
            r = subprocess.run([sys.executable, "-I", str(self.dir / "parent.py")], capture_output=True, text=True, env=env)
        return (r.returncode, r.stdout, r.stderr), log.read_text().split("\n")

    def test_each_child_call_gives_what_the_started_child_gives(self):
        want, real_log = self.transcript(False)
        got, inproc_log = self.transcript(True)
        self.assertEqual(want[0], 0, want)
        for w, g in zip(want[1].splitlines(), got[1].splitlines()):
            self.assertEqual(g, w)
        self.assertEqual(got, want)
        self.assertEqual(set(x.split()[0] for x in real_log if x), {"real"})
        ran_real = sorted(x.split()[1] for x in inproc_log if x.startswith("real"))
        self.assertEqual(ran_real, ["kid.py", "kid.py"], "only the two children whose stderr is inherited (check_output, and stdout=PIPE alone) "
                                                         "start for real; the sleeper does too, and does not log")
        self.assertEqual(sum(x.startswith("inproc") for x in inproc_log), 14)

    def test_a_child_rewritten_between_calls_runs_its_new_text(self):
        fake = self.dir / "bin" / "fakegh"
        (self.dir / "p3.py").write_text("import subprocess\nprint(subprocess.run(['fakegh', 'v', '0'], capture_output=True, text=True).stdout, end='')\n")
        seen = []
        for word in ("first", "second"):
            fake.write_text(FAKEGH.replace('print("gh"', 'print(%r' % word))
            inproc._STARTED.add("child:" + inproc._digest(fake))   # its real start is behind it: this call runs in process
            seen.append(inproc.run_script(self.dir / "p3.py", env=dict(self.env, CHILD_LOG=str(self.dir / "log3"), INPROC_CHILDREN="1")).stdout.split()[0])
        self.assertEqual(seen, ["first", "second"])

    def test_a_copy_of_a_program_already_started_runs_in_process_and_a_changed_copy_starts_for_real(self):
        """A suite that copies its fakes or scripts into each test's own folder pays one real start per program, not one per copy."""
        log = self.dir / "log4"
        copies = []
        for i, text in enumerate((KID, KID, KID + "# changed\n")):
            c = self.dir / ("copy%d" % i)
            c.mkdir()
            (c / "kid.py").write_text(text)
            copies.append(c / "kid.py")
        (self.dir / "p4.py").write_text("import subprocess, sys\nfor k in %r: subprocess.run([sys.executable, k, 'quiet'], capture_output=True)\n" % [str(c) for c in copies])
        inproc.run_script(self.dir / "p4.py", env=dict(self.env, CHILD_LOG=str(log), INPROC_CHILDREN="1"))
        kinds = [x.split()[0] for x in log.read_text().split("\n") if x]
        self.assertEqual(kinds, ["real", "inproc", "real"])

    def test_the_first_start_of_each_child_is_real_and_the_flag_turns_it_off(self):
        (self.dir / "p2.py").write_text("import subprocess, sys\nfor _ in range(3): subprocess.run([sys.executable, %r, 'quiet'], capture_output=True)\n" % str(self.dir / "kid.py"))
        log = self.dir / "log2"
        inproc._STARTED.discard("child:" + inproc._digest(self.dir / "kid.py"))
        inproc.run_script(self.dir / "p2.py", env=dict(self.env, CHILD_LOG=str(log), INPROC_CHILDREN="1"))
        self.assertEqual(log.read_text().split(), ["real", "kid.py", "inproc", "kid.py", "inproc", "kid.py"])
        log.unlink()
        inproc.run_script(self.dir / "p2.py", env=dict(self.env, CHILD_LOG=str(log), INPROC_CHILDREN="0"))
        self.assertEqual(log.read_text().split(), ["real", "kid.py"] * 3)

    def test_python_child_with_x_pycache_prefix_runs_in_process(self):
        kid = self.dir / "kid.py"
        parsed = inproc._python_child([sys.executable, "-I", "-X", "pycache_prefix=/var/empty", str(kid), "arg1"], self.env, str(self.dir))
        self.assertEqual(parsed, (str(kid), True, str(kid), ["arg1"]))


class EnvironmentTest(unittest.TestCase):
    """The call's environment is swapped in and out by what differs, and every call leaves os.environ and sys.modules as it found them."""

    def test_an_environment_equal_to_the_current_one_changes_nothing_and_one_value_changed_is_one_set(self):
        calls = []
        with unittest.mock.patch.object(os, "putenv", lambda *a: calls.append(("put", os.fsdecode(a[0])))), unittest.mock.patch.object(os, "unsetenv", lambda *a: calls.append(("unset", os.fsdecode(a[0])))):
            inproc.become_environment(dict(os.environ))
            self.assertEqual(calls, [])
            with unittest.mock.patch.dict(os.environ, {"INPROC_T": "a"}):
                calls.clear()
                inproc.become_environment({**os.environ, "INPROC_T": "b"})
                self.assertEqual(calls, [("put", "INPROC_T")])
                self.assertEqual(os.environ["INPROC_T"], "b")

    def test_added_or_removed_names_or_another_order_give_exactly_the_wanted_environment_and_back(self):
        before = dict(os.environ)
        some = next(iter(before))
        for wanted in ({"ONLY": "1"}, {**before, "EXTRA": "x"}, {k: v for k, v in before.items() if k != some}, dict(reversed(list(before.items())))):
            with inproc.environment(wanted):
                self.assertEqual(list(os.environ.items()), list(wanted.items()))
            self.assertEqual(list(os.environ.items()), list(before.items()))

    def test_names_added_to_the_end_or_taken_off_it_are_the_only_variables_touched(self):
        """The calls of a test run are almost all of these two kinds (an environment with one or two names more, then the way back), and each used to unset and set every variable."""
        calls = []
        before = dict(os.environ)
        names = list(before)
        cases = {
            "added at the end": ({**before, "INPROC_A": "1", "INPROC_B": "2"}, {("put", "INPROC_A"), ("put", "INPROC_B")}),
            "taken off the end": ({k: before[k] for k in names[:-2]}, {("unset", names[-1]), ("unset", names[-2])}),
            "a value changed in the middle and one name added": ({**before, names[1]: before[names[1]] + "x", "INPROC_A": "1"}, {("put", names[1]), ("put", "INPROC_A")}),
            "a name taken from the middle": ({k: v for k, v in before.items() if k != names[2]}, {("unset", name) for name in names[2:]} | {("put", name) for name in names[3:]}),
        }
        with unittest.mock.patch.object(os, "putenv", lambda *a: calls.append(("put", os.fsdecode(a[0])))), unittest.mock.patch.object(os, "unsetenv", lambda *a: calls.append(("unset", os.fsdecode(a[0])))):
            for label, (wanted, touched) in cases.items():
                with self.subTest(label):
                    try:
                        calls.clear()
                        inproc.become_environment(wanted)
                        self.assertEqual(list(os.environ.items()), list(wanted.items()))
                        self.assertEqual(set(calls), touched)
                        self.assertEqual(len(calls), len(touched), "each variable once")
                    finally:
                        os.environ.clear()
                        os.environ.update(before)

    def test_the_environment_is_put_back_when_the_block_raises(self):
        before = list(os.environ.items())
        with self.assertRaises(ZeroDivisionError):
            with inproc.environment({"ONLY": "1"}):
                1 / 0
        self.assertEqual(list(os.environ.items()), before)

    def test_the_user_modules_found_by_name_and_identity_are_those_user_module_finds(self):
        want = {name: m for name, m in list(sys.modules.items()) if inproc._user_module(m)}
        self.assertEqual(inproc._user_modules(), want)
        self.assertIn(__name__, want)
        sys.modules["inproc_fake_user_module"] = fake = unittest.mock.Mock(__file__=str(Path(tempfile.gettempdir()) / "fake_user.py"))
        try:
            self.assertIs(inproc._user_modules()["inproc_fake_user_module"], fake)
            sys.modules["inproc_fake_user_module"] = unittest.mock.Mock(__file__=os.__file__)   # another object under the same name: asked again
            self.assertNotIn("inproc_fake_user_module", inproc._user_modules())
        finally:
            del sys.modules["inproc_fake_user_module"]

    def test_a_resolved_path_entry_is_the_one_the_resolve_gives(self):
        for entry in [p for p in sys.path if p] + [str(Path(__file__).resolve().parent)]:
            self.assertEqual(inproc._real_dir(entry), str(Path(entry).resolve()) + os.sep)
            self.assertEqual(inproc._real_dir(entry), str(Path(entry).resolve()) + os.sep, "again, from the cache")

    def test_a_call_that_swaps_the_environment_for_a_shorter_one_leaves_os_environ_and_sys_modules_as_they_were(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(d, ignore_errors=True))
        (d / "s.py").write_text("import os, sys\nprint(sorted(os.environ))\nos.environ['GONE'] = '1'\n")
        env, modules = list(os.environ.items()), set(sys.modules)
        out = inproc.run_script(d / "s.py", env={"PATH": os.environ.get("PATH", "")}).stdout
        self.assertEqual(out.strip(), "['PATH']")
        self.assertEqual((list(os.environ.items()), set(sys.modules)), (env, modules))


if __name__ == "__main__":
    unittest.main()
