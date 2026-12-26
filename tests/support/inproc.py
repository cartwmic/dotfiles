"""Run a Python command-line script in this process, the way a new process would run it, and get back what `subprocess.run` would.

A test that checks a script by starting it pays for a new interpreter every time (about 25 ms of CPU in a pod, more with imports). Most of a
suite's CPU goes there. `run_script` runs the same file with the same argv, standard input, environment and exit code, in this process, so a test
can keep its real start for the first call (or a few that check the process itself) and call the script this way for the rest.

What is the same as a started process:
  - the script's own code runs afresh each call (new globals, `__name__ == "__main__"`), so its module-level state and environment reads start clean;
  - modules the script imported from its own folder during the call (its helpers) are dropped afterwards; a helper the test had already imported stays loaded and is shared with the test and later calls;
  - sys.path, sys.argv, sys.stdin, sys.stdout, sys.stderr, the environment, the time zone, atexit handlers and the alarm (SIGALRM and its timer) are isolated to the call and put back when it ends;
  - `sys.exit(n)` becomes the return code; an uncaught exception prints its traceback to stderr and returns 1; a string passed to exit goes to stderr, code 1.
What is not the same: the working folder (pass `cwd` to change it for the call), other signals, and anything that replaces the process (`os.execv`, `os._exit`).
A test of those starts a real process.
"""
import atexit
import contextlib
import hashlib
import importlib.machinery
import io
import locale
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
import types
import warnings
from pathlib import Path
from unittest import mock


_COMPILED = {}   # sha256 of a source text -> its code object, compiled once


class _Sink(io.RawIOBase):
    """The pipe a started process writes to: bytes in the order its buffered streams flush them."""

    def __init__(self):
        self.data = bytearray()

    def writable(self):
        return True

    def write(self, b):
        self.data += b
        return len(b)


class _Through(io.BufferedWriter):
    """A started python's stderr reaches the pipe at every write, newline or not."""

    def write(self, b):
        n = super().write(b)
        self.flush()
        return n


def _streams(merge, unbuffered=False):
    """stdout and stderr built as a started python builds them for pipes: stdout block-buffered (or write-through when
    PYTHONUNBUFFERED is set in a non-isolated run), stderr written through with backslashreplace, so output written to
    one pipe (stderr=STDOUT) comes out in the order a real process gives."""
    out_sink = _Sink()
    err_sink = out_sink if merge else _Sink()
    if unbuffered:
        stdout = io.TextIOWrapper(_Through(out_sink), encoding="utf-8", newline="\n", line_buffering=True, write_through=True)
    else:
        stdout = io.TextIOWrapper(io.BufferedWriter(out_sink, io.DEFAULT_BUFFER_SIZE), encoding="utf-8", newline="\n")
    stderr = io.TextIOWrapper(_Through(err_sink), encoding="utf-8", errors="backslashreplace", newline="\n", line_buffering=True, write_through=True)
    return stdout, stderr, out_sink, err_sink


def _flush(*streams):
    for stream in streams:
        try:
            stream.flush()
        except (ValueError, OSError):   # the script closed it
            pass


def _refile(code, filename):
    """`code` as if compiled from `filename`: the same text compiled at another path differs only in co_filename, here and in its nested code."""
    if code.co_filename == filename:
        return code
    return code.replace(co_filename=filename, co_consts=tuple(_refile(c, filename) if isinstance(c, types.CodeType) else c for c in code.co_consts))


def compiled(source, filename):
    """compile(source, filename, "exec"), once per text: the same script or helper copied into each test's own folder, or imported again by
    every in-process call (bytecode writing is off), compiles once, as a real install reads its .pyc instead of compiling again."""
    data = source if isinstance(source, bytes) else source.encode("utf-8", "surrogatepass")
    key = (hashlib.sha256(data).digest(), isinstance(source, bytes))
    code = _COMPILED.get(key)
    if code is None:
        code = _COMPILED[key] = compile(source, filename, "exec", dont_inherit=True)
    return _refile(code, str(filename))


_REAL_SOURCE_TO_CODE = importlib.machinery.SourceFileLoader.source_to_code


def _source_to_code(self, data, path, *args, **kw):
    """The import system's compile of a .py file, through `compiled`; any other form (an optimize level, a newer signature's extra) as it was."""
    if args or kw:
        return _REAL_SOURCE_TO_CODE(self, data, path, *args, **kw)
    return compiled(data, path)


def compiled_imports():
    """While open, .py imports compile through `compiled` (an in-process call imports its helpers again each time, with bytecode writing off)."""
    return mock.patch.object(importlib.machinery.SourceFileLoader, "source_to_code", _source_to_code)


def _code(script):
    """The compiled script, by its text: a test that rewrites a fake between calls gets the new one."""
    return compiled(script.read_text(encoding="utf-8"), str(script))


_LIBS = None
_IN_LIBS = {}   # a module file -> whether it resolves into _LIBS: every start of a non-isolated child asks for each loaded module, and a resolve is a dozen lstat calls


def _user_module(module):
    """True for a module loaded from outside the standard library and installed packages (a script's helper, a test's module)."""
    global _LIBS
    if _LIBS is None:
        import sysconfig
        _LIBS = tuple({str(Path(sysconfig.get_paths()[k]).resolve()) + os.sep for k in ("stdlib", "platstdlib", "purelib", "platlib")})
    f = getattr(module, "__file__", None)
    if not f:
        return False
    in_libs = _IN_LIBS.get(f)
    if in_libs is None:
        in_libs = os.path.realpath(f).startswith(_LIBS)
        if os.path.isabs(f):   # a relative one resolves against the folder of the moment
            _IN_LIBS[f] = in_libs
    return not in_libs and module is not sys.modules.get(__name__)


_CLASSIFIED = {}   # module name -> (the module object, whether it is a user module): an object is classified once, not on every call


def _user_modules():
    """{name: module} for each module in sys.modules that `_user_module` calls a user module. A call used to ask about every loaded module (500 or more)
    each time; now a module object (same name, same object) is asked about once. A module with a relative __file__ is asked each time, as `_user_module` does."""
    found = {}
    for name, module in list(sys.modules.items()):
        seen = _CLASSIFIED.get(name)
        if seen is None or seen[0] is not module or not os.path.isabs(getattr(module, "__file__", None) or "/"):
            seen = _CLASSIFIED[name] = (module, _user_module(module))
        if seen[1]:
            found[name] = module
    return found


_PATH_REAL = {}   # an absolute sys.path entry -> its resolved folder with a trailing separator


def _real_dir(entry):
    """str(Path(entry).resolve()) + os.sep, kept for an absolute entry (a call's sys.path holds the same few folders every time)."""
    real = _PATH_REAL.get(entry)
    if real is None:
        real = str(Path(entry).resolve()) + os.sep
        if os.path.isabs(entry):   # a relative one resolves against the folder of the moment
            _PATH_REAL[entry] = real
    return real


def become_environment(wanted):
    """os.environ holds exactly `wanted` afterwards: the same names, values and order. `mock.patch.dict(os.environ, wanted, clear=True)` unsets and sets every
    variable twice a call (600,000 putenv and unsetenv calls in a run, most of them to put back what was there); this sets only what differs.
    The names both lists start with, in the same order, stay where they are (a changed value is set in place); the names after them are removed, and the
    wanted ones after them are added in order. A call that adds names to the end (`{**os.environ, "X": "1"}`) or takes them off the end (the way back) touches
    only those names. A call with nothing in common clears and fills, as that did."""
    have = os.environ
    have_names, want_names = list(have), list(wanted)
    common = 0
    for a, b in zip(have_names, want_names):
        if a != b:
            break
        common += 1
    for name in have_names[common:]:
        del have[name]
    for name in want_names[:common]:
        if have[name] != wanted[name]:
            have[name] = wanted[name]
    for name in want_names[common:]:
        have[name] = wanted[name]


@contextlib.contextmanager
def environment(wanted):
    """`wanted` as the whole environment for the length of the block, the one before put back (names, values and order) after it."""
    saved = dict(os.environ)
    become_environment(wanted)
    try:
        yield
    finally:
        become_environment(saved)


@contextlib.contextmanager
def _own_alarm():
    """A started process takes its alarm with it when it ends. An alarm the script set here would go off later, in the middle of another test, so the one from before the call is put back."""
    handler, timer = signal.getsignal(signal.SIGALRM), signal.getitimer(signal.ITIMER_REAL)
    try:
        yield
    finally:
        if signal.getsignal(signal.SIGALRM) is not handler:  # only the main thread can have changed it
            signal.setitimer(signal.ITIMER_REAL, *timer)
            signal.signal(signal.SIGALRM, handler)


@contextlib.contextmanager
def _own_atexit():
    """Keep atexit handlers registered during an in-process call inside that call: run them in LIFO order before os.environ and streams are restored, skip them on timeout, and never leave them on the parent process."""
    handlers = []

    def register(func, *args, **kwargs):
        handlers.append((func, args, kwargs))
        return func

    def unregister(func):
        handlers[:] = [item for item in handlers if item[0] != func]

    with mock.patch.object(atexit, "register", register), mock.patch.object(atexit, "unregister", unregister):
        try:
            yield
        except _Expired:
            handlers.clear()
            raise
        finally:
            while handlers:
                func, args, kwargs = handlers.pop()
                try:
                    func(*args, **kwargs)
                except Exception:
                    traceback.print_exc()


def _execute(script, args, stdin_bytes, env, cwd, argv0, isolated=True, merge=False, bytecode=True):
    """Run `script` as __main__ in this process; returns (status, stdout bytes, stderr bytes). `isolated` False is `python SCRIPT` (the script's
    folder first on sys.path, and no module of this process's own folders visible to it): how a child started by its shebang runs."""
    script = Path(script).resolve()
    folder = str(script.parent)
    code = _code(script)
    unbuffered = not isolated and bool((env if env is not None else os.environ).get("PYTHONUNBUFFERED"))
    stdout, stderr, out_sink, err_sink = _streams(merge, unbuffered=unbuffered)
    stdin = io.TextIOWrapper(io.BytesIO(stdin_bytes or b""), encoding="utf-8")
    before_path, before_flag = list(sys.path), sys.dont_write_bytecode
    if not bytecode:
        sys.dont_write_bytecode = True   # python -B
    before_cwd = os.getcwd()
    hidden = {}
    if not isolated:
        hidden = _user_modules()
        for name in hidden:
            del sys.modules[name]
        _user_module(sys)   # sets _LIBS
        sys.path[:] = [folder] + [p for p in before_path if p.endswith(".zip") or (p and _real_dir(p).startswith(_LIBS))]
    before_modules = set(sys.modules)
    status = 0
    # `python -I` keeps the script's own folder off sys.path unless the script adds it, and ignores PYTHON* variables: neither is added here.
    with contextlib.ExitStack() as stack:
        stack.enter_context(environment(dict(os.environ) if env is None else env))
        stack.enter_context(mock.patch.object(sys, "argv", [argv0 or str(script), *map(str, args)]))
        stack.enter_context(mock.patch.object(sys, "stdin", stdin))
        stack.enter_context(contextlib.redirect_stdout(stdout))
        stack.enter_context(contextlib.redirect_stderr(stderr))
        stack.callback(_flush, stdout, stderr)   # as a process's exit does: stdout, then stderr, after atexit handlers
        stack.enter_context(_children())
        stack.enter_context(_own_alarm())
        stack.enter_context(compiled_imports())
        stack.callback(os.chdir, before_cwd)
        if cwd is not None:
            os.chdir(cwd)
        stack.enter_context(_own_atexit())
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
        except _Expired:
            raise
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
    time.tzset()
    sys.path[:], sys.dont_write_bytecode = before_path, before_flag
    for name in set(sys.modules) - before_modules:
        module_file = getattr(sys.modules[name], "__file__", None)
        if not isolated or (module_file and Path(module_file).resolve().parent == script.parent):
            del sys.modules[name]
    sys.modules.update(hidden)
    return status, bytes(out_sink.data), bytes(err_sink.data)


class _Expired(BaseException):
    """A call's time ran out: not an exception the script can catch, so it ends the call as a kill would."""


@contextlib.contextmanager
def _deadline(seconds, cmd):
    """subprocess.TimeoutExpired out of the call after `seconds`, as subprocess.run's timeout gives (main thread only; None waits forever)."""
    if not seconds or threading.current_thread() is not threading.main_thread():
        yield
        return

    def expired(*_):
        raise _Expired()
    before = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    except _Expired:
        raise subprocess.TimeoutExpired(cmd, seconds) from None
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)


def run_script(script, *args, input=None, env=None, cwd=None, argv0=None, isolated=True, bytecode=True):
    """Like `subprocess.run([python, "-I", script, *args], input=input, env=env, capture_output=True, text=True)`, in this process.
    `isolated=False` is `python script` instead: the script's folder first on sys.path (its sibling modules import), no module of the test's own.
    `bytecode=False` adds -B: no .pyc is written for what the script imports.

    `env` is the whole environment the script sees (default: this process's own). `input` is text. Returns a CompletedProcess with text stdout and stderr.
    A Python program the script starts with subprocess.run is run in this process too (see `_children`).
    """
    clock_dir = (os.environ if env is None else env).get("FAKE_CLOCK_DIR")
    if clock_dir and not isolated:
        import fake_clock
        with fake_clock.inproc_clock(clock_dir):
            status, out, err = _execute(script, args, (input or "").encode("utf-8"), env, cwd, argv0, isolated=isolated, bytecode=bytecode)
    else:
        status, out, err = _execute(script, args, (input or "").encode("utf-8"), env, cwd, argv0, isolated=isolated, bytecode=bytecode)
    return subprocess.CompletedProcess([sys.executable, *(["-I"] if isolated else []), *([] if bytecode else ["-B"]), str(Path(script).resolve()), *map(str, args)], status,
                                       out.decode("utf-8", "replace"), err.decode("utf-8", "replace"))


# ---- Python programs that an in-process script starts --------------------------------------------------------------------------------
# A script run here that starts another Python program with subprocess.run (a fake gh on PATH, a helper script, `python3 -I x.py`) would
# pay a new interpreter for it. Such a child runs in this process too, under the same rule as `run`: the first start of each program is
# real, later ones are in process. Only what can be the same is taken: subprocess.run (and check_output, which calls it) with a list
# of arguments, both output streams captured or dropped (PIPE, DEVNULL, or stderr=STDOUT), standard input from `input` or nothing; a
# program this interpreter would run (`python3 [-I] FILE` or a file whose first line is a plain python3 shebang, or a two-line sh
# wrapper that execs python3 on a file); and a program that does nothing a process does differently (signals, threads, sleeping, exiting
# without cleanup, its own pid). Anything else is started for real. INPROC_CHILDREN=0 in the test's environment starts every child.
# test_inproc.py holds the in-process child to the started one, case by case.
_GENUINE_RUN = subprocess.run
_KWARGS = {"input", "capture_output", "stdout", "stderr", "stdin", "text", "universal_newlines", "encoding", "errors", "env", "cwd", "check", "timeout"}
_PROCESS_ONLY = re.compile(r"os\._exit|os\.exec|os\.fork|os\.kill|os\.setsid|os\.getpid|os\.getppid|os\.read\(|signal|thread|atexit|sleep|"
                           r"multiprocessing|asyncio|faulthandler|select\.|/proc/|fileno\(|sys\.__std|isatty|os\.dup")
_PLAIN = {}
_WRAPPER = re.compile(r'#!/bin/sh\nexec python3 "([^"$`\\]+)" "\$@"\n?')


def _same_python(path):
    return path and os.path.realpath(path) == os.path.realpath(sys.executable)


def _python_child(args, env, cwd):
    """(script, isolated, argv0, arguments) when `args` starts a Python program this process can run, else None."""
    if not isinstance(args, (list, tuple)) or not args or not all(isinstance(a, (str, os.PathLike)) for a in args):
        return None
    argv = [os.fspath(a) for a in args]
    if not all(isinstance(a, str) for a in argv):
        return None
    path = (os.environ if env is None else env).get("PATH", os.defpath)
    prog = argv[0]
    if os.sep in prog:
        exe = prog if os.path.isabs(prog) else os.path.join(cwd or os.getcwd(), prog)
    else:
        exe = shutil.which(prog, path=path)
    if not exe or not os.path.isfile(exe):
        return None
    if re.fullmatch(r"python3(\.\d+)?", os.path.basename(prog)) or exe == sys.executable:
        if not _same_python(exe):
            return None
        rest, isolated = argv[1:], False
        while rest:
            if rest[0] == "-I":
                rest, isolated = rest[1:], True
            elif len(rest) >= 2 and rest[0] == "-X" and rest[1].startswith("pycache_prefix="):
                rest = rest[2:]
            else:
                break
        if not rest or rest[0].startswith("-"):
            return None
        script = rest[0] if os.path.isabs(rest[0]) else os.path.join(cwd or os.getcwd(), rest[0])
        return (script, isolated, rest[0], rest[1:]) if os.path.isfile(script) else None
    with open(exe, "rb") as f:
        head = f.read(400)
    m = re.fullmatch(rb"#!(/usr/bin/env python3|/\S*python3(?:\.\d+)?)[ \t]*\n.*", head, re.S)
    if m:
        interpreter = m.group(1).decode()
        interpreter = shutil.which("python3", path=path) if interpreter.startswith("/usr/bin/env") else interpreter
        return (exe, False, exe, argv[1:]) if _same_python(interpreter) else None
    w = _WRAPPER.fullmatch(head.decode("utf-8", "replace"))
    if w and _same_python(shutil.which("python3", path=path)) and os.path.isfile(w.group(1)):
        return w.group(1), False, w.group(1), argv[1:]
    return None


def _digest(script):
    import hashlib
    with open(script, "rb") as f:
        return hashlib.sha1(f.read()).hexdigest()


def _plain(script):
    """True when the program does nothing that a process does differently from a call in this process."""
    try:
        text = Path(script).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    if text not in _PLAIN:
        _PLAIN[text] = not _PROCESS_ONLY.search(text)
    return _PLAIN[text]


def _decode(data, encoding, errors):
    return data.decode(encoding, errors).replace("\r\n", "\n").replace("\r", "\n")   # as subprocess's text mode


def _run_child(real, args, kw):
    if os.environ.get("INPROC_CHILDREN") == "0" or set(kw) - _KWARGS:
        return real(args, **kw)
    out, err = kw.get("stdout"), kw.get("stderr")
    if kw.get("capture_output"):
        if out is not None or err is not None:
            return real(args, **kw)
        out = err = subprocess.PIPE
    if out not in (subprocess.PIPE, subprocess.DEVNULL) or err not in (subprocess.PIPE, subprocess.DEVNULL, subprocess.STDOUT):
        return real(args, **kw)
    if kw.get("stdin") not in (None, subprocess.DEVNULL) or (kw.get("stdin") is not None and kw.get("input") is not None):
        return real(args, **kw)
    env, cwd = kw.get("env"), kw.get("cwd")
    cwd = os.fspath(cwd) if cwd is not None else None
    found = _python_child(args, env, cwd)
    if found is None:
        return real(args, **kw)
    script, isolated, argv0, rest = found
    key = "child:" + _digest(script)   # by content: a test's fresh temporary copy of the same program is not a new program
    if key not in _STARTED or not _plain(script):
        _STARTED.add(key)
        return real(args, **kw)
    text = bool(kw.get("text") or kw.get("universal_newlines") or kw.get("encoding") or kw.get("errors"))
    encoding, errors = kw.get("encoding") or locale.getpreferredencoding(False), kw.get("errors") or "strict"
    data = kw.get("input")
    if isinstance(data, str):
        data = data.encode(encoding, errors)
    child_env = None if env is None else {os.fsdecode(k): os.fsdecode(v) for k, v in env.items()}
    status, o, e = _execute(script, rest, data or b"", child_env, cwd, argv0, isolated=isolated, merge=err is subprocess.STDOUT)
    stdout = None if out is subprocess.DEVNULL else (_decode(o, encoding, errors) if text else o)
    stderr = None if err is not subprocess.PIPE else (_decode(e, encoding, errors) if text else e)
    if kw.get("check") and status:
        raise subprocess.CalledProcessError(status, args, stdout, stderr)
    return subprocess.CompletedProcess(args, status, stdout, stderr)


@contextlib.contextmanager
def _children():
    """subprocess.run, for the length of an in-process script, runs the Python programs it can in this process (see above)."""
    if subprocess.run is not _GENUINE_RUN:   # already in place for an outer script, or a test has its own stand-in: leave it
        yield
        return

    def run(*args, **kw):
        if len(args) != 1:
            return _GENUINE_RUN(*args, **kw)
        return _run_child(_GENUINE_RUN, args[0], kw)
    with mock.patch.object(subprocess, "run", run):
        yield


_STARTED = set()


def run(script, *args, input=None, env=None, cwd=None, command=None, timeout=None, isolated=True, bytecode=True):
    """What a suite uses in place of `subprocess.run([python, "-I", script, ...], capture_output=True, text=True)`.

    A script is started for real the first time a run uses it (that start checks the file as a process: its shebang-free launch, its exit code and
    its streams, `-I` and all). Every later run of the same script calls it in this process with `run_script`.
    `command` names the command when one command has several copies on disk (a suite that copies the script for each test): the first run of any copy
    is the real start and later runs of every copy are in process. It defaults to the script's path.
    `timeout` (seconds) raises subprocess.TimeoutExpired from either form, as subprocess.run does, when the script has not ended by then.
    `isolated=False` runs `python script` (no -I) in both forms: for a script that imports a module from its own folder.
    `bytecode=False` runs `python -B` in both forms: nothing the script imports writes a .pyc.
    """
    script = str(script)
    if isolated and (os.environ if env is None else env).get("FAKE_CLOCK_DIR"):
        raise ValueError("inproc.run(..., isolated=True) uses python3 -I which ignores PYTHONPATH and FakeClock(python=True); pass isolated=False or use clock.real_time(...)")
    key = command or script
    argv = [sys.executable, *(["-I"] if isolated else []), *([] if bytecode else ["-B"]), script, *map(str, args)]
    if key not in _STARTED:
        _STARTED.add(key)
        return subprocess.run(argv, input=input or "", capture_output=True, text=True, env=env, cwd=cwd, timeout=timeout)
    with _deadline(timeout, argv):
        return run_script(script, *args, input=input, env=env, cwd=cwd, isolated=isolated, bytecode=bytecode)
