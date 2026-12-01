"""Run a Python command-line script in this process, the way a new process would run it, and get back what `subprocess.run` would.

A test that checks a script by starting it pays for a new interpreter every time (about 25 ms of CPU in a pod, more with imports). Most of a
suite's CPU goes there. `run_script` runs the same file with the same argv, standard input, environment and exit code, in this process, so a test
can keep its real start for the first call (or a few that check the process itself) and call the script this way for the rest.

What is the same as a started process:
  - the script's own code runs afresh each call (new globals, `__name__ == "__main__"`), so its module-level state and environment reads start clean;
  - modules the script imported from its own folder during the call (its helpers) are dropped afterwards; a helper the test had already imported stays loaded and is shared with the test and later calls;
  - sys.path, sys.argv, sys.stdin, sys.stdout, sys.stderr, the environment and the time zone are put back when the call ends;
  - `sys.exit(n)` becomes the return code; an uncaught exception prints its traceback to stderr and returns 1; a string passed to exit goes to stderr, code 1.
What is not the same: the working folder (pass `cwd` to change it for the call), signals, and anything that replaces the process (`os.execv`, `os._exit`).
A test of those starts a real process.
"""
import contextlib
import io
import os
import subprocess
import sys
import time
import traceback
import warnings
from pathlib import Path
from unittest import mock

_CODE = {}


def _text_out():
    return io.TextIOWrapper(io.BytesIO(), encoding="utf-8", newline="")


def _text(stream):
    stream.flush()
    return stream.buffer.getvalue().decode("utf-8", "replace")


def run_script(script, *args, input=None, env=None, cwd=None, argv0=None):
    """Like `subprocess.run([python, "-I", script, *args], input=input, env=env, capture_output=True, text=True)`, in this process.

    `env` is the whole environment the script sees (default: this process's own). `input` is text. Returns a CompletedProcess with text stdout and stderr.
    """
    script = Path(script).resolve()
    folder = str(script.parent)
    code = _CODE.get(script)
    if code is None:
        code = _CODE[script] = compile(script.read_text(encoding="utf-8"), str(script), "exec")
    stdout, stderr = _text_out(), _text_out()
    stdin = io.TextIOWrapper(io.BytesIO((input or "").encode("utf-8")), encoding="utf-8")
    before_modules = set(sys.modules)
    before_path, before_flag = list(sys.path), sys.dont_write_bytecode
    before_cwd = os.getcwd()
    status = 0
    # `python -I` keeps the script's own folder off sys.path unless the script adds it, and ignores PYTHON* variables: neither is added here.
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.dict(os.environ, dict(os.environ) if env is None else env, clear=True))
        stack.enter_context(mock.patch.object(sys, "argv", [argv0 or str(script), *map(str, args)]))
        stack.enter_context(mock.patch.object(sys, "stdin", stdin))
        stack.enter_context(contextlib.redirect_stdout(stdout))
        stack.enter_context(contextlib.redirect_stderr(stderr))
        if cwd is not None:
            os.chdir(cwd)
        time.tzset()
        stack.enter_context(warnings.catch_warnings())
        warnings.resetwarnings()  # a started python runs with its own defaults, not unittest's "show everything"
        warnings.simplefilter("ignore")
        warnings.filterwarnings("default", category=Warning)
        for kind in (DeprecationWarning, PendingDeprecationWarning, ImportWarning, ResourceWarning):
            warnings.filterwarnings("ignore", category=kind)
        warnings.filterwarnings("default", category=DeprecationWarning, module="__main__")
        try:
            exec(code, {"__name__": "__main__", "__file__": str(script), "__builtins__": __builtins__})
        except SystemExit as exit_:
            if exit_.code is None:
                status = 0
            elif isinstance(exit_.code, int):
                status = exit_.code
            else:
                print(exit_.code, file=sys.stderr)
                status = 1
        except BaseException:
            traceback.print_exc()
            status = 1
        finally:
            os.chdir(before_cwd)
    time.tzset()
    sys.path[:], sys.dont_write_bytecode = before_path, before_flag
    for name in set(sys.modules) - before_modules:
        module_file = getattr(sys.modules[name], "__file__", None)
        if module_file and Path(module_file).resolve().parent == script.parent:
            del sys.modules[name]
    return subprocess.CompletedProcess([sys.executable, "-I", str(script), *map(str, args)], status, _text(stdout), _text(stderr))


_STARTED = set()


def run(script, *args, input=None, env=None, cwd=None, command=None):
    """What a suite uses in place of `subprocess.run([python, "-I", script, ...], capture_output=True, text=True)`.

    A script is started for real the first time a run uses it (that start checks the file as a process: its shebang-free launch, its exit code and
    its streams, `-I` and all). Every later run of the same script calls it in this process with `run_script`.
    `command` names the command when one command has several copies on disk (a suite that copies the script for each test): the first run of any copy
    is the real start and later runs of every copy are in process. It defaults to the script's path.
    """
    script = str(script)
    key = command or script
    if key not in _STARTED:
        _STARTED.add(key)
        return subprocess.run([sys.executable, "-I", script, *map(str, args)], input=input or "", capture_output=True, text=True, env=env, cwd=cwd)
    return run_script(script, *args, input=input, env=env, cwd=cwd)
