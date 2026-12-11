"""test-ledger Python hook: records each unittest result as one row line in a row file.

Loaded by Python at start-up when this folder is on PYTHONPATH (the cluster job sets it). At start-up it imports only os and sys.
It does its work once a process imports unittest: that process is the runner. The runner then
  - exports NOSKIP_RUNNER_PID=<its pid>, so every Python it starts is inert (a nested runner, a fixture child, a setup script);
  - takes the wrapper folder off its own PATH, so a test sees the PATH it would see with no hook (cause 2 in docs/no-skip-gate.md);
  - records each test's result.
A Python that never imports unittest stays inert. It does nothing unless NOSKIP_ROOT (the repo folder) and an output folder are set,
and NOSKIP_IN_TEST and NOSKIP_RUNNER_PID are unset. The output folder is NOSKIP_OUT, or KGATE_OUT when NOSKIP_OUT is
unset: every kgate pod has KGATE_OUT=/out, so the hook needs NOSKIP_ROOT as its only switch on the cluster.

Output: $NOSKIP_OUT (or $KGATE_OUT) /test-results/py-<pid>-<n>.jsonl, one file per unittest run in a process. The file is created at its
first test (or first row) with a start line {"kind": "start", "pid": N}. Before each test it gets {"kind": "started", "test_id": ...}.
Each result is a row line
    {"test_id": "<file relative to NOSKIP_ROOT>::<unittest id>", "result": "passed|failed|skipped|unrecorded",
     "reason": "...", "real_path": true|false}
then one totals line {"kind": "totals", "rows": N}, written in stopTestRun. A run interrupted by a KeyboardInterrupt gets no totals line.
atexit is a best-effort totals writer only: a process that dies part-way leaves a start line and no totals line, which the reader
(ledger.py) reads as ended early.

A test whose result class reported no outcome (a subclass that skipped super()) gets an "unrecorded" row.
A SkipTest or error raised in setUpClass gives one row per test method of that class.
"""

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_BIN = os.path.join(_HERE, "bin")
_STATE = {"depth": 0, "cur": None, "run": None, "seq": 0}
_CLASS_HOOK = r"^(setUpClass|tearDownClass) \((.+)\)$"


def _chain_system_sitecustomize():
    """This file shadows any other sitecustomize on the path; run that one too."""
    for entry in sys.path:
        base = os.path.abspath(entry or os.curdir)
        if base == _HERE:
            continue
        candidate = os.path.join(base, "sitecustomize.py")
        if os.path.isfile(candidate):
            import importlib.util
            spec = importlib.util.spec_from_file_location("_noskip_system_sitecustomize", candidate)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return


def _dirs():
    root = os.environ.get("NOSKIP_ROOT")
    out = os.environ.get("NOSKIP_OUT") or os.environ.get("KGATE_OUT")
    if not root or not out:
        return None
    return os.path.realpath(root), os.path.realpath(out)


def _inert():
    """No switch, a test's own child, or a child of a runner: this process loads and writes nothing more."""
    return _dirs() is None or bool(os.environ.get("NOSKIP_IN_TEST")) or bool(os.environ.get("NOSKIP_RUNNER_PID"))


def _writes_here():
    """Rows are written outside any test, or inside the test whose pid NOSKIP_IN_TEST names. A fork made inside a test does not write."""
    marker = os.environ.get("NOSKIP_IN_TEST")
    return not marker or marker == str(os.getpid())


def _open_run(out):
    """The row file of this process's current run. A forked child abandons its parent's file and starts its own.
    The file is created with its start line, so a process that dies part-way leaves a file the reader can tell from a refused one."""
    import json
    pid = os.getpid()
    run = _STATE["run"]
    if run is not None and run["pid"] == pid:
        return run
    _STATE["run"] = None  # inherited across fork: not ours to write or close
    folder = os.path.join(out, "test-results")
    os.makedirs(folder, exist_ok=True)
    _STATE["seq"] += 1
    path = os.path.join(folder, f"py-{pid}-{_STATE['seq']}.jsonl")
    run = {"pid": pid, "fh": open(path, "w", encoding="utf-8"), "rows": 0}
    run["fh"].write(json.dumps({"kind": "start", "pid": pid}, sort_keys=True) + "\n")
    run["fh"].flush()
    _STATE["run"] = run
    return run


def _interrupted():
    """A KeyboardInterrupt is in flight, so the run did not finish. Inside a finally during that propagation, sys.exc_info() names it."""
    return isinstance(sys.exc_info()[1], KeyboardInterrupt)


def _finish_run(complete=True):
    """Close this process's row file. Only a complete run gets its totals line: an interrupted one is left without it, so the reader
    reads the file as ended early."""
    import json
    run = _STATE["run"]
    if run is None or run["pid"] != os.getpid():
        return
    if complete:
        run["fh"].write(json.dumps({"kind": "totals", "rows": run["rows"]}) + "\n")
    run["fh"].close()
    _STATE["run"] = None


def _at_exit():
    """Best effort. A run that reached stopTestRun is already closed. A test still in progress at exit gets no totals line."""
    _finish_run(complete=_STATE["depth"] == 0)


def _relative_file(module_name, root):
    module = sys.modules.get(module_name)
    filename = getattr(module, "__file__", None)
    if not filename:
        return None
    rel = os.path.relpath(os.path.realpath(filename), root).replace(os.sep, "/")
    if rel.startswith(".."):
        return None
    return rel


def _emit(test_id_base, test_module, result, reason, real_path, dirs):
    import json
    if not _writes_here():
        return
    root, out = dirs
    rel = _relative_file(test_module, root)
    if rel is None:
        return
    run = _open_run(out)
    row = {"test_id": f"{rel}::{test_id_base}", "result": result, "reason": reason or "", "real_path": bool(real_path)}
    run["fh"].write(json.dumps(row, sort_keys=True) + "\n")
    run["fh"].flush()
    run["rows"] += 1


def _write_started(test):
    """Before a test runs, its id goes to the row file as a started line. A process that dies inside the test leaves it there,
    so the reader can name the test. Written only where a row would be written (see _writes_here)."""
    import json
    dirs = _dirs()
    if dirs is None or not _writes_here():
        return
    root, out = dirs
    rel = _relative_file(type(test).__module__, root)
    if rel is None:
        return
    run = _open_run(out)
    run["fh"].write(json.dumps({"kind": "started", "test_id": f"{rel}::{test.id()}"}, sort_keys=True) + "\n")
    run["fh"].flush()


def _is_real_path(test):
    method = getattr(test, "_testMethodName", None)
    fn = getattr(type(test), method, None) if method else None
    return bool(getattr(fn, "_noskip_real_path", False))


def _set_result(cur, result, reason):
    """failed beats skipped beats passed. The first reason given for the winning result is kept."""
    rank = {"passed": 1, "skipped": 2, "failed": 3}
    if cur["result"] is None or rank[result] > rank[cur["result"]]:
        cur["result"] = result
        cur["reason"] = reason or ""


def _class_rows(holder, result, reason, dirs):
    """setUpClass / tearDownClass raised: every test method of that class gets one row."""
    import re
    import unittest
    match = re.match(_CLASS_HOOK, str(getattr(holder, "description", "")))
    if not match:
        return
    dotted = match.group(2)
    module_name, _, class_name = dotted.rpartition(".")
    module = sys.modules.get(module_name)
    cls = getattr(module, class_name, None) if module else None
    if not isinstance(cls, type):
        return
    loader = unittest.TestLoader()
    for name in loader.getTestCaseNames(cls):
        _emit(f"{dotted}.{name}", module_name, result, reason, False, dirs)


def _strip_wrappers():
    """Take the wrapper folder off this process's PATH by realpath, wherever it is listed. runner.py puts it first; a test must not see it.
    The shell keeps the wrappers, so node or bun that the shell starts are still recorded."""
    if "PATH" not in os.environ:
        return
    here = os.path.realpath(_BIN)
    kept = [entry for entry in os.environ["PATH"].split(os.pathsep) if not (entry and os.path.realpath(entry) == here)]
    os.environ["PATH"] = os.pathsep.join(kept)


def _patch_unittest():
    import atexit
    import functools
    import unittest
    base = unittest.TestResult
    originals = {name: getattr(base, name) for name in (
        "startTest", "stopTest", "stopTestRun", "addSuccess", "addSkip", "addFailure", "addError",
        "addExpectedFailure", "addUnexpectedSuccess", "addSubTest")}

    def wrap(name, body):
        orig = originals[name]

        @functools.wraps(orig)
        def wrapper(self, *args, **kwargs):
            body(self, *args, **kwargs)
            return orig(self, *args, **kwargs)
        setattr(base, name, wrapper)

    def cur_for(test):
        cur = _STATE["cur"]
        if _STATE["depth"] == 1 and cur is not None and cur["test"] is test:
            return cur
        return None

    def start(self, test):
        _STATE["depth"] += 1
        if _STATE["depth"] == 1:
            _STATE["cur"] = {"test": test, "result": None, "reason": ""}
            os.environ["NOSKIP_IN_TEST"] = str(os.getpid())
            _write_started(test)

    def stop(self, test):
        dirs = _dirs()
        cur = cur_for(test)
        if cur is not None and dirs is not None:
            if cur["result"] is None:
                cur["result"] = "unrecorded"
                cur["reason"] = "interrupted" if _interrupted() else "no result class reported an outcome"
            _emit(test.id(), type(test).__module__, cur["result"], cur["reason"], _is_real_path(test), dirs)
        _STATE["depth"] = max(0, _STATE["depth"] - 1)
        if _STATE["depth"] == 0:
            _STATE["cur"] = None
            os.environ.pop("NOSKIP_IN_TEST", None)

    def stop_run(self):
        _finish_run(complete=not _interrupted())

    def add_skip(self, test, reason):
        cur = cur_for(test)
        if cur is not None:
            _set_result(cur, "skipped", str(reason))
            return
        dirs = _dirs()
        if dirs is not None and _STATE["depth"] == 0 and type(test).__name__ == "_ErrorHolder":
            _class_rows(test, "skipped", str(reason), dirs)

    def add_error(self, test, err, *rest):
        cur = cur_for(test)
        if cur is not None:
            _set_result(cur, "failed", "error")
            return
        dirs = _dirs()
        if dirs is not None and _STATE["depth"] == 0 and type(test).__name__ == "_ErrorHolder":
            _class_rows(test, "failed", "class-level error", dirs)

    def add_failure(self, test, err, *rest):
        cur = cur_for(test)
        if cur is not None:
            _set_result(cur, "failed", "failure")

    def add_success(self, test):
        cur = cur_for(test)
        if cur is not None:
            _set_result(cur, "passed", "")

    def add_expected(self, test, err):
        cur = cur_for(test)
        if cur is not None:
            _set_result(cur, "passed", "expected failure")

    def add_unexpected(self, test):
        cur = cur_for(test)
        if cur is not None:
            _set_result(cur, "failed", "unexpected success")

    def add_subtest(self, test, subtest, err):
        cur = cur_for(test)
        if cur is not None and err is not None:
            _set_result(cur, "failed", "subtest failure")

    wrap("startTest", start)
    wrap("stopTest", stop)
    wrap("stopTestRun", stop_run)
    wrap("addSuccess", add_success)
    wrap("addSkip", add_skip)
    wrap("addFailure", add_failure)
    wrap("addError", add_error)
    wrap("addExpectedFailure", add_expected)
    wrap("addUnexpectedSuccess", add_unexpected)
    wrap("addSubTest", add_subtest)
    atexit.register(_at_exit)


def _activate():
    """unittest has just loaded in this process, so this process is the runner. Only a process that started with the hook live gets here."""
    sys.meta_path[:] = [finder for finder in sys.meta_path if not isinstance(finder, _UnittestWatcher)]
    os.environ["NOSKIP_RUNNER_PID"] = str(os.getpid())
    _strip_wrappers()
    _patch_unittest()


class _UnittestWatcher(object):
    """A meta-path finder that waits for `import unittest`. It takes the real spec from the other finders, wraps that loader's
    exec_module so the hook activates once unittest has loaded, and returns the spec unchanged. It imports nothing."""

    def find_spec(self, name, path=None, target=None):
        if name != "unittest":
            return None
        spec = None
        for finder in list(sys.meta_path):
            if finder is self:
                continue
            find = getattr(finder, "find_spec", None)
            if find is None:
                continue
            spec = find(name, path, target)
            if spec is not None:
                break
        loader = getattr(spec, "loader", None)
        if loader is None or not hasattr(loader, "exec_module"):
            return None
        real_exec = loader.exec_module

        def exec_module(module):
            real_exec(module)
            _activate()

        loader.exec_module = exec_module
        return spec


def _start():
    if _inert():
        return
    if "unittest" in sys.modules:
        _activate()
        return
    sys.meta_path.insert(0, _UnittestWatcher())


_chain_system_sitecustomize()
_start()
