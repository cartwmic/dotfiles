"""test-ledger Python hook: records each unittest result as one row line in a row file.

Loaded by Python at start-up when this folder is on PYTHONPATH (the cluster job sets it). Does nothing unless NOSKIP_ROOT
(the repo folder) is set, and NOSKIP_IN_TEST is unset. The output folder is NOSKIP_OUT, or KGATE_OUT when NOSKIP_OUT is
unset: every kgate pod has KGATE_OUT=/out, so the hook needs NOSKIP_ROOT as its only switch on the cluster.

Output: $NOSKIP_OUT (or $KGATE_OUT) /test-results/py-<pid>-<n>.jsonl, one file per unittest run in a process. Each file is row lines
    {"test_id": "<file relative to NOSKIP_ROOT>::<unittest id>", "result": "passed|failed|skipped|unrecorded",
     "reason": "...", "real_path": true|false}
then one totals line {"kind": "totals", "rows": N}. The file is totalled in stopTestRun, or at exit if no run ended.

A test whose result class reported no outcome (a subclass that skipped super()) gets an "unrecorded" row.
A SkipTest or error raised in setUpClass gives one row per test method of that class.
"""

import atexit
import functools
import importlib.util
import json
import os
import re
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_STATE = {"depth": 0, "cur": None, "run": None, "seq": 0}
_CLASS_HOOK = re.compile(r"^(setUpClass|tearDownClass) \((.+)\)$")


def _chain_system_sitecustomize():
    """This file shadows any other sitecustomize on the path; run that one too."""
    for entry in sys.path:
        base = os.path.abspath(entry or os.curdir)
        if base == _HERE:
            continue
        candidate = os.path.join(base, "sitecustomize.py")
        if os.path.isfile(candidate):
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


def _open_run(out):
    """The row file of this process's current run. A forked child abandons its parent's file and starts its own."""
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
    _STATE["run"] = run
    return run


def _finish_run():
    run = _STATE["run"]
    if run is None or run["pid"] != os.getpid():
        return
    run["fh"].write(json.dumps({"kind": "totals", "rows": run["rows"]}) + "\n")
    run["fh"].close()
    _STATE["run"] = None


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
    root, out = dirs
    rel = _relative_file(test_module, root)
    if rel is None:
        return
    run = _open_run(out)
    row = {"test_id": f"{rel}::{test_id_base}", "result": result, "reason": reason or "", "real_path": bool(real_path)}
    run["fh"].write(json.dumps(row, sort_keys=True) + "\n")
    run["fh"].flush()
    run["rows"] += 1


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
    match = _CLASS_HOOK.match(str(getattr(holder, "description", "")))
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


def _install():
    # A process started inside a test (NOSKIP_IN_TEST set by startTest) writes nothing: fixture runs and nested runners.
    if os.environ.get("NOSKIP_IN_TEST") or _dirs() is None:
        return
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
            os.environ["NOSKIP_IN_TEST"] = "1"

    def stop(self, test):
        dirs = _dirs()
        cur = cur_for(test)
        if cur is not None and dirs is not None:
            if cur["result"] is None:
                cur["result"], cur["reason"] = "unrecorded", "no result class reported an outcome"
            _emit(test.id(), type(test).__module__, cur["result"], cur["reason"], _is_real_path(test), dirs)
        _STATE["depth"] = max(0, _STATE["depth"] - 1)
        if _STATE["depth"] == 0:
            _STATE["cur"] = None
            os.environ.pop("NOSKIP_IN_TEST", None)

    def stop_run(self):
        _finish_run()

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
    atexit.register(_finish_run)


_chain_system_sitecustomize()
_install()
