"""Contract: inproc.run gives what `python3 -I SCRIPT ARGS` gives, for the scripts the suites run through it.

Each case runs once as a real interpreter and once through inproc.run, and compares exit code, stdout and stderr. The cases cover a
normal run, a usage error (exit 2 from argparse), an error exit with a reason on stderr, a dry run that prints a plan, and an uncaught
exception. After every in-process run the test process must be as it was: sys.argv, sys.path, sys.dont_write_bytecode, the loaded
modules, and file descriptors 1 and 2.
"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import inproc

HERE = Path(__file__).resolve().parent


class InprocContractTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rad-inproc-"))
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)
        (self.tmp / "boom.py").write_text('import sys\nprint("before")\nsys.stdout.flush()\nraise ValueError("boom")\n')
        (self.tmp / "who.py").write_text('import sys\nprint(__name__, __file__, sys.modules["__main__"].__file__, sys.argv[0])\n')
        (self.tmp / "child.py").write_text('import subprocess, sys\nprint("parent 1", flush=True)\nsubprocess.run(["sh", "-c", "echo child out; echo child err >&2"])\n'
                                           'print("parent 2")\nsys.exit("a reason")\n')

    def cases(self):
        return [
            (HERE / "proof_sources.py", ["g14"]),
            (HERE / "proof_sources.py", []),
            (HERE / "check_record.py", ["--device", "nope"]),
            (HERE / "check_record.py", ["--device", "g14", "--record", str(self.tmp / "missing.json")]),
            (HERE / "live_run.py", ["g14", "--dry-run"]),
            (self.tmp / "boom.py", []),
            (self.tmp / "who.py", ["x"]),
            (self.tmp / "child.py", []),
        ]

    def state(self):
        return (list(sys.argv), list(sys.path), sys.dont_write_bytecode, set(sys.modules), os.fstat(1).st_ino, os.fstat(2).st_ino)

    def test_each_script_gives_what_python3_dash_I_gives_and_leaves_the_process_as_it_was(self):
        for script, args in self.cases():
            with self.subTest(script=script.name, args=args):
                want = subprocess.run([sys.executable, "-I", str(script), *args], capture_output=True, text=True, timeout=60,
                                      env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
                before = self.state()
                got = inproc.run(script, *args)
                self.assertEqual(self.state(), before)
                if script.name == "boom.py":   # a traceback names the frames that ran it: compare all but those
                    self.assertEqual((got.returncode, got.stdout), (want.returncode, want.stdout))
                    self.assertEqual(got.stderr.splitlines()[-1], want.stderr.splitlines()[-1])
                    continue
                self.assertEqual((got.returncode, got.stdout, got.stderr), (want.returncode, want.stdout, want.stderr))

    def test_a_script_is_compiled_once_whatever_the_folder_it_is_copied_to_and_a_changed_text_runs_as_changed(self):
        text = 'import sys\nprint(__name__, __file__)  # %s\n' % os.urandom(8).hex()   # a text no other test compiled
        before = len(inproc.support_inproc._COMPILED)
        for n in range(3):
            folder = self.tmp / ("copy%d" % n)
            folder.mkdir()
            (folder / "who.py").write_text(text)
            self.assertEqual(inproc.run(folder / "who.py").stdout.split()[1], str(folder / "who.py"), "each copy reports its own path")
        self.assertEqual(len(inproc.support_inproc._COMPILED), before + 1)
        (self.tmp / "who.py").write_text('print("new text")\n')
        self.assertEqual(inproc.run(self.tmp / "who.py").stdout, "new text\n")


if __name__ == "__main__":
    unittest.main()
