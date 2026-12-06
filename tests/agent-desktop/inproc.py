"""Run a Python script of this folder as `python3 -I SCRIPT ARGS` would, in the test's own process.

A new interpreter costs about 0.2 CPU seconds for these scripts (mostly imports); the suites start check_record.py, proof_sources.py and
live_run.py dozens of times. `run` runs the script as __main__ from its own file (so a copied tree's script is the one that runs), with
sys.argv set, file descriptors 1 and 2 pointed at files (so output from the script's own child processes is caught too, in order), and
returns a CompletedProcess with the exit code `python3` would give: SystemExit's code, 1 with a traceback for an uncaught exception.
Afterwards sys.argv, sys.dont_write_bytecode, sys.path and the modules the script imported are put back, so one run cannot leak into
the next; test_inproc.py holds `run` to a real `python3 -I` on the same scripts.
"""
import importlib.util
import io
import locale
import os
import subprocess
import sys
import tempfile
import traceback
import types
from pathlib import Path

# tests/support/inproc.py holds `compiled`: a script's text compiled once for the whole run, not once per call (this folder's own inproc.py has the same name, so load it by path).
_spec = importlib.util.spec_from_file_location("support_inproc", Path(__file__).resolve().parents[1] / "support" / "inproc.py")
support_inproc = importlib.util.module_from_spec(_spec)
sys.modules["support_inproc"] = support_inproc
_spec.loader.exec_module(support_inproc)

ENC = locale.getpreferredencoding(False)   # what python3 writes and subprocess.run(text=True) reads


def run(script, *args):
    script = str(script)
    saved = (list(sys.argv), sys.dont_write_bytecode, list(sys.path), set(sys.modules), sys.stdout, sys.stderr)
    saved_main = sys.modules["__main__"]
    sys.stdout.flush()
    sys.stderr.flush()
    files = [tempfile.TemporaryFile(), tempfile.TemporaryFile()]
    fds = [os.dup(1), os.dup(2)]
    rc = 0
    try:
        os.dup2(files[0].fileno(), 1)
        os.dup2(files[1].fileno(), 2)
        sys.stdout = io.TextIOWrapper(io.FileIO(1, "w", closefd=False), encoding=ENC)
        sys.stderr = io.TextIOWrapper(io.FileIO(2, "w", closefd=False), encoding=ENC, line_buffering=True, errors="backslashreplace")
        sys.argv = [script, *args]
        sys.dont_write_bytecode = True   # as the tests' PYTHONDONTWRITEBYTECODE=1: no __pycache__ in a copied tree
        sys.path[:] = [p for p in saved[2] if p not in ("", os.getcwd())]   # -I: neither the script's folder nor the working folder
        try:
            # What runpy.run_path(script, run_name="__main__") does for a file, with the compile shared between calls: a module that stands in for
            # __main__ while the script runs, with the globals runpy gives it.
            with io.open_code(script) as f:
                code = support_inproc.compiled(f.read(), script)
            main = types.ModuleType("__main__")
            main.__dict__.update(__file__=script, __cached__=None, __doc__=None, __loader__=None, __package__="", __spec__=None)
            sys.modules["__main__"] = main
            exec(code, main.__dict__)
        except SystemExit as e:
            if e.code is None:
                rc = 0
            elif isinstance(e.code, int):
                rc = e.code
            else:
                print(e.code, file=sys.stderr)
                rc = 1
        except BaseException:
            traceback.print_exc()
            rc = 1
        sys.stdout.flush()
        sys.stderr.flush()
    finally:
        sys.modules["__main__"] = saved_main
        os.dup2(fds[0], 1)
        os.dup2(fds[1], 2)
        os.close(fds[0])
        os.close(fds[1])
        sys.argv = saved[0]
        sys.dont_write_bytecode = saved[1]
        sys.path[:] = saved[2]
        for name in set(sys.modules) - saved[3]:
            del sys.modules[name]
        sys.stdout, sys.stderr = saved[4], saved[5]
    out = []
    for f in files:
        f.seek(0)
        out.append(f.read().decode(ENC))
        f.close()
    return subprocess.CompletedProcess([sys.executable, "-I", script, *args], rc, out[0], out[1])
