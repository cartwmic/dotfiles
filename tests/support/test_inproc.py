"""inproc.run_script gives what a started process gives, for the cases the suites that use it rely on."""
import os
import subprocess
import sys
import tempfile
import unittest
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


if __name__ == "__main__":
    unittest.main()
