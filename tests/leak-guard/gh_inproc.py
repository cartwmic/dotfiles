"""Run scripts/gh-wrapper in this process instead of as a new Python, and give the answer a real start gives.

Starting the wrapper as a process costs a Python start, the compile of a 1,000-line script (a __main__ script is never cached) and its imports, and the suite
starts it hundreds of times. Here the script's source is compiled once, then run with the call's argv, environment, working directory and standard input,
with file descriptors 0, 1 and 2 pointed at files, so that anything the wrapper starts (the real gh, the leak-guard text check) inherits them as it would from
a real start. The wrapper's own children stay real processes. Its hand-over to the real gh (os.execv, os.execve) cannot replace the test process: it becomes
a child that runs to the end, and the call ends with that child's exit status, as the replaced process would have.

Left to a real start, because the in-process form cannot be the same: a terminal as standard input, signals sent to the wrapper, a wrapper found by a
shell through PATH, process groups. GH_WRAPPER_REAL_STARTS=1 makes every call a real start.

The wrapper's leak-guard check (`LEAK_GUARD_BIN text ...`, standard input from /dev/null, output to the wrapper's own streams) runs in this process too,
after that guard's first real start (by content, as tests/support/inproc.py does for its children): what it prints goes to file descriptors 1 and 2,
where a started guard's would. So does the real gh it hands over to or runs as a child (os.execv, subprocess.Popen) when that gh is a Python program
that does nothing a process does differently (tests/support/inproc.py's rule): it reads what is left of standard input, or what the wrapper writes to it.
Python programs the wrapper runs with subprocess.run and captured output go through tests/support/inproc.py's children rule. INPROC_CHILDREN=0
starts every one of them.
"""
import contextlib
import io
import os
import signal
import subprocess
import sys
import tempfile
import threading
import traceback
import warnings
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import inproc  # noqa: E402  (runs a Python program in this process the way a start would)

REAL_STARTS = bool(os.environ.get("GH_WRAPPER_REAL_STARTS"))
_LIB_MODULES = ("gh_classify", "gh_layers", "gh_budget", "gh_rewrite", "gh_log", "gh_policy", "gh_comment", "gh_comment_check", "gh_agent_header")
_SIGNALS = tuple(getattr(signal, n) for n in ("SIGTERM", "SIGHUP", "SIGINT", "SIGALRM", "SIGPIPE", "SIGCHLD", "SIGUSR1", "SIGUSR2") if hasattr(signal, n))


class _Replaced(BaseException):
    """The wrapper handed over to the real gh: the call ends with gh's own exit status (negative for a signal, as a real start reports it)."""

    def __init__(self, rc):
        self.rc = rc


def _compiled(path):
    return inproc.compiled(Path(path).read_text(), str(path))


def _program(cmd, env):
    """(script, isolated) when `cmd` starts a Python program to run in this process: plain, and already started for real once (same content);
    else None, and the first start of a plain program is marked so the next one runs here."""
    if os.environ.get("INPROC_CHILDREN") == "0":
        return None
    found = inproc._python_child(list(cmd), env, None)
    if found is None or not inproc._plain(found[0]):
        return None
    key = "child:" + inproc._digest(found[0])
    if key not in inproc._STARTED:
        inproc._STARTED.add(key)
        return None
    return found[0], found[1]


def _rest_of_stdin():
    chunks = []
    while True:
        chunk = os.read(0, 65536)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)


def _in_process(found, argv, stdin, env):
    """Run the program in this process as `argv` would start it; its output goes to file descriptors 1 and 2. Returns its exit status."""
    status, out, err = inproc._execute(found[0], list(argv)[1:], stdin, {os.fsdecode(k): os.fsdecode(v) for k, v in env.items()}, None, argv[0],
                                       isolated=found[1])
    _write_all(1, out)
    _write_all(2, err)
    return status


class _Child:
    """What a caller uses of a Popen, for a program run in this process: it runs inside communicate() (or wait()), then returncode is its status.
    Nothing can signal it while it runs, so send_signal, terminate and kill after it are no-ops, as for a process that has ended."""

    stdin = stdout = stderr = None

    def __init__(self, found, args, piped, env):
        self.args, self._found, self._piped, self._env = args, found, piped, env
        self.returncode = None

    def communicate(self, input=None, timeout=None):
        if self.returncode is None:
            self.returncode = _in_process(self._found, self.args, (input or b"") if self._piped else _rest_of_stdin(), self._env)
        return None, None

    def wait(self, timeout=None):
        self.communicate()
        return self.returncode

    def poll(self):
        return self.returncode

    def send_signal(self, sig):
        pass

    terminate = kill = lambda self: None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.wait()


def _popen(real):
    """subprocess.Popen for the wrapper's call: a plain Python program with inherited output (and standard input inherited or piped) runs here."""
    def popen(*args, **kw):
        cmd = args[0] if len(args) == 1 else kw.get("args")
        if (len(args) == 1 and set(kw) <= {"stdin", "env"} and kw.get("stdin") in (None, subprocess.PIPE) and isinstance(cmd, list) and cmd
                and all(isinstance(a, str) for a in cmd)):
            env = dict(os.environ) if kw.get("env") is None else kw["env"]
            found = _program(cmd, env)
            if found:
                return _Child(found, cmd, kw.get("stdin") is subprocess.PIPE, env)
        return real(*args, **kw)
    return popen


def _hand_over():
    def execv(path, argv):
        execve(path, argv, os.environ)

    def execve(path, argv, env):
        for stream in (sys.stdout, sys.stderr):
            stream.flush()
        found = _program([path] + list(argv)[1:], env)
        if found:
            raise _Replaced(_in_process(found, list(argv), _rest_of_stdin(), env))
        done = subprocess.run([path] + list(argv)[1:], env=dict(env), executable=path)      # fds 0, 1 and 2 are the call's own
        raise _Replaced(done.returncode)
    return execv, execve


def _write_all(fd, data):
    while data:
        data = data[os.write(fd, data):]


def _guard_check(real):
    """subprocess.run for the wrapper's call: its leak-guard check in this process once that guard has had a real start, anything else as it was."""
    def run(*args, **kw):
        cmd = args[0] if len(args) == 1 else kw.get("args")
        guard = os.environ.get("LEAK_GUARD_BIN")
        if (len(args) != 1 or set(kw) != {"stdin"} or kw["stdin"] is not subprocess.DEVNULL or not isinstance(cmd, list) or not guard
                or not cmd or cmd[0] != guard or not os.path.isfile(guard) or os.environ.get("INPROC_CHILDREN") == "0"):
            return real(*args, **kw)
        key = "guard:" + inproc._digest(guard)
        if key not in inproc._STARTED:
            inproc._STARTED.add(key)
            return real(*args, **kw)
        env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CONFIG_DIR"}   # the wrapper's env drops the host's config folder (WrapperBase.env)
        status, out, err = inproc._execute(guard, cmd[1:], b"", env, None, guard, isolated=False)   # a shebang start: not -I
        _write_all(1, out)
        _write_all(2, err)
        return subprocess.CompletedProcess(cmd, status)
    return run


def _read(path):
    with open(path, "rb") as f:
        return f.read()


@contextlib.contextmanager
def _process_state(argv, env, cwd, timeout):
    """This process looking like a fresh one started with `argv`, `env` and `cwd`: restored whatever the code under it does."""
    saved_env, saved_argv, saved_path, saved_cwd = dict(os.environ), sys.argv, list(sys.path), os.getcwd()
    saved_streams = (sys.stdin, sys.stdout, sys.stderr)
    saved_modules = {n: sys.modules.pop(n) for n in _LIB_MODULES if n in sys.modules}
    saved_umask = os.umask(0)
    os.umask(saved_umask)
    saved_handlers = {n: signal.getsignal(n) for n in _SIGNALS}
    saved_ppid, saved_exec = os.getppid, (os.execv, os.execve)
    inproc.become_environment(env)
    sys.argv = argv
    sys.path[:] = [os.path.dirname(argv[0])] + [p for p in saved_path if not os.path.exists(os.path.join(p or ".", "gh_layers.py"))]      # the path of a fresh start: other tests put the real lib on it
    os.getppid = os.getpid      # a real start's parent is this process: the wrapper's log names its caller from it
    armed = timeout and threading.current_thread() is threading.main_thread()
    if armed:
        def expired(*_):
            raise subprocess.TimeoutExpired(argv, timeout)
        signal.signal(signal.SIGALRM, expired)
        signal.setitimer(signal.ITIMER_REAL, timeout)
    try:
        if cwd is not None:
            os.chdir(cwd)
        yield
    finally:
        if armed:
            signal.setitimer(signal.ITIMER_REAL, 0)
        os.getppid = saved_ppid
        os.execv, os.execve = saved_exec
        for n, h in saved_handlers.items():
            signal.signal(n, h if h is not None else signal.SIG_DFL)
        os.umask(saved_umask)
        os.chdir(saved_cwd)
        for n in _LIB_MODULES:
            sys.modules.pop(n, None)
        sys.modules.update(saved_modules)
        sys.path[:] = saved_path
        sys.stdin, sys.stdout, sys.stderr = saved_streams
        sys.argv = saved_argv
        inproc.become_environment(saved_env)


def run(script, args, env, cwd=None, stdin=b"", timeout=60):
    """The wrapper at `script` run with `args` as `script ARGS` would: (exit code, stdout bytes, stderr bytes). `stdin` is bytes or text."""
    script = str(script)
    if isinstance(stdin, str):
        stdin = stdin.encode()
    code = _compiled(script)
    argv = [script, *args]
    for stream in (sys.stdout, sys.stderr):
        stream.flush()
    with tempfile.TemporaryDirectory(prefix="gh-inproc-") as d:
        paths = [os.path.join(d, n) for n in ("in", "out", "err")]
        with open(paths[0], "wb") as f:
            f.write(stdin)
        saved_fds = [os.dup(n) for n in (0, 1, 2)]
        files = [os.open(paths[0], os.O_RDONLY), os.open(paths[1], os.O_WRONLY | os.O_CREAT), os.open(paths[2], os.O_WRONLY | os.O_CREAT)]
        rc = 0
        try:
            for n, fd in enumerate(files):
                os.dup2(fd, n)
            py_in = io.TextIOWrapper(io.FileIO(0, "r", closefd=False), encoding="utf-8", errors="surrogateescape")
            py_out = io.TextIOWrapper(io.FileIO(1, "w", closefd=False), encoding="utf-8", errors="surrogateescape", write_through=True)
            py_err = io.TextIOWrapper(io.FileIO(2, "w", closefd=False), encoding="utf-8", errors="backslashreplace", write_through=True)
            with _process_state(argv, env, cwd, timeout), warnings.catch_warnings(), inproc._children(), inproc.compiled_imports(), \
                    mock.patch.object(subprocess, "run", _guard_check(subprocess.run)), mock.patch.object(subprocess, "Popen", _popen(subprocess.Popen)):
                warnings.simplefilter("ignore")
                sys.stdin, sys.stdout, sys.stderr = py_in, py_out, py_err
                os.execv, os.execve = _hand_over()
                try:
                    exec(code, {"__name__": "__main__", "__file__": script})
                except _Replaced as e:
                    rc = e.rc
                except SystemExit as e:
                    rc = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
                    if isinstance(e.code, str):
                        print(e.code, file=py_err)
                except subprocess.TimeoutExpired:
                    raise
                except BaseException:
                    traceback.print_exc(file=py_err)
                    rc = 1
                for stream in (py_out, py_err):
                    stream.flush()
        finally:
            for n, fd in enumerate(saved_fds):
                os.dup2(fd, n)
                os.close(fd)
            for fd in files:
                os.close(fd)
        return rc, _read(paths[1]), _read(paths[2])


def run_for_real(script, args, env, cwd=None, stdin=b"", timeout=60):
    """The same call as a started process."""
    done = subprocess.run([str(script), *args], cwd=None if cwd is None else str(cwd), input=stdin.encode() if isinstance(stdin, str) else stdin,
                          capture_output=True, env=env, timeout=timeout)
    return done.returncode, done.stdout, done.stderr


def completed(script, args, env, cwd=None, stdin="", timeout=60, text=True):
    """A CompletedProcess, in-process unless GH_WRAPPER_REAL_STARTS is set."""
    rc, out, err = (run_for_real if REAL_STARTS else run)(script, args, env, cwd, stdin, timeout)
    if text:
        out, err = out.decode(errors="replace"), err.decode(errors="replace")
    return subprocess.CompletedProcess([str(script), *args], rc, out, err)
