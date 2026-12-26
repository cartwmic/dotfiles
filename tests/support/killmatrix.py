#!/usr/bin/env python3
"""Kill table for one test suite: which test ids fail under each mutant of the suite's mutate.py, plus each test's cost unmutated.

    python3 tests/support/killmatrix.py SUITE_DIR OUT.json [-p PATTERN] [--skip ID_PART ...]    (MUTATE_JOBS parallel runs, default 3)

SUITE_DIR is a folder under tests/ with a mutate.py. Its MUTATIONS entries are read in either layout the repo uses:
(name, old, new[, file relative to the repo root]) with mutate.SCRIPT as the default file, or (property, name, old, new) on mutate.SCRIPT.
Each mutant runs in its own copy of the repo with the one file edited, so mutants of any file run in parallel and the repo is never
touched. Every selected test (the suite less any --skip match) runs under every mutant (no -f), so a mutant's list is every
selected test that kills it, not only the first.

OUT.json: {"suite", "pattern", "skip", "cost": {test_id: [wall_s, child_cpu_s]}, "baseline_failed": [...], "kills": {mutant: [test_id, ...]},
"errors": {...}}. A test listed under no mutant kills nothing in this set: that is a gap in the mutant set, not a test to remove.
A committed table may carry "made_on" (the commit, run URL and file blobs it was made on), added by hand after the run.

It prints its selection first ("selection: N tests ..., M left out whose id contains one of: ..."), and every run, this one's and
the mutate.py runs that use kills(), appends one JSON line to $XDG_STATE_HOME/dotfiles-mutate/runs.jsonl (default ~/.local/state).
"""
import datetime
import argparse
import importlib.util
import json
import os
import re
import resource
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FAILED = re.compile(r"^(?:FAIL|ERROR): (\w+) \(([\w.]+)\)", re.M)


def load_mutants(suite):
    spec = importlib.util.spec_from_file_location("suite_mutate", ROOT / suite / "mutate.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    default = Path(getattr(m, "SCRIPT", "")).resolve().relative_to(ROOT) if hasattr(m, "SCRIPT") else None
    out = []
    for item in m.MUTATIONS:
        if len(item) == 4 and (ROOT / item[3]).is_file():
            name, old, new, path = item
        elif len(item) == 4:
            _prop, name, old, new = item
            path = default
        else:
            name, old, new = item
            path = default
        out.append((name, str(path), old, new))
    return out


def copy_repo(dst):
    if sys.platform == "darwin":
        subprocess.run(["cp", "-cR", str(ROOT), dst], check=True)  # APFS clone: no data copied
    else:
        subprocess.run(["cp", "-a", "--reflink=auto", str(ROOT), dst], check=True)


def discover(root, suite, pattern, skip=(), counts=None):
    """The suite's tests, minus every test whose id contains one of the skip strings (tests kept whatever the table says: leaving them
    out can only make the table claim fewer kills for the kept set, never more). counts, a dict, gets "found" and "skipped"."""
    def flat(s):
        for t in s:
            yield from (flat(t) if isinstance(t, unittest.TestSuite) else [t])
    tests = list(flat(unittest.TestLoader().discover(str(root / suite), pattern=pattern, top_level_dir=str(root / suite))))
    kept = [t for t in tests if not any(k in t.id() for k in skip)]
    if counts is not None:
        counts.update(found=len(tests), skipped=len(tests) - len(kept))
    return unittest.TestSuite(kept)


def log_run(record):
    """One JSON line per run, kept after the terminal is gone: which mutants were tried on which tree and what each gave."""
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "dotfiles-mutate"
    state.mkdir(parents=True, exist_ok=True)
    head = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    # a run on uncommitted edits (the usual case while writing mutants) must not read as a run on the clean commit
    edited = subprocess.run(["git", "-C", str(ROOT), "status", "--porcelain", "--untracked-files=no"], capture_output=True, text=True).stdout.splitlines()
    line = dict(record, ts=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"), head=head or None,
                edited_files=len(edited))
    with open(state / "runs.jsonl", "a") as f:
        f.write(json.dumps(line, sort_keys=True) + "\n")


def child(suite, pattern, skip):
    """Run in a mutated copy (this file's copy): the filtered suite, failures named on stderr as unittest prints them."""
    os.chdir(ROOT / suite)
    sys.path.insert(0, str(ROOT / suite))
    res = unittest.TextTestRunner(verbosity=0).run(discover(ROOT, suite, pattern, skip))
    return 0 if res.wasSuccessful() else 1


def baseline(suite, pattern, skip, counts=None):
    """Run the suite once in this process, unmutated, timing each test (wall, and cpu of the child processes it waited for)."""
    cost = {}

    class Timed(unittest.TextTestResult):
        def startTest(self, test):
            self._t = (time.monotonic(), resource.getrusage(resource.RUSAGE_CHILDREN))
            super().startTest(test)

        def stopTest(self, test):
            w0, r0 = self._t
            r1 = resource.getrusage(resource.RUSAGE_CHILDREN)
            cost[test.id()] = [round(time.monotonic() - w0, 3), round((r1.ru_utime - r0.ru_utime) + (r1.ru_stime - r0.ru_stime), 3)]
            super().stopTest(test)

    os.chdir(ROOT / suite)
    sys.path.insert(0, str(ROOT / suite))
    res = unittest.TextTestRunner(resultclass=Timed, verbosity=0, stream=open(os.devnull, "w")).run(discover(ROOT, suite, pattern, skip, counts))
    return cost, sorted(t.id() for t, _ in res.failures + res.errors)


def kills(suite, pattern, mutant, skip=()):
    name, path, old, new = mutant
    text = (ROOT / path).read_text()
    if text.count(old) != 1:
        return name, None, "pattern found %d times in %s" % (text.count(old), path)
    with tempfile.TemporaryDirectory() as d:
        copy = Path(d) / "repo"
        copy_repo(str(copy))
        # a cached .pyc from the unmutated run would win over a same-size edit made in the same second: no cache in the copy
        for cache in list(copy.rglob("__pycache__")):
            shutil.rmtree(cache, ignore_errors=True)
        (copy / path).write_text(text.replace(old, new))
        try:
            r = subprocess.run([sys.executable, str(copy / "tests/support/killmatrix.py"), "--child", suite, "-p", pattern]
                               + ["--skip=" + k for k in skip], cwd=str(copy / suite), env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"),
                               capture_output=True, text=True, timeout=int(os.environ.get("MUTATE_TIMEOUT", "3600")))
        # real-clock: a hung mutation is inconclusive and must be reported separately
        except subprocess.TimeoutExpired as e:
            return name, None, "timed out after %d s" % e.timeout
    # "FAIL: meth (module.Class.meth)" on Python 3.11+, "(module.Class)" before
    ids = sorted({cls if cls.endswith("." + meth) else "%s.%s" % (cls, meth) for meth, cls in FAILED.findall(r.stderr)})
    if r.returncode != 0 and not ids:
        return name, ids, "suite failed with no test named: " + r.stderr[-300:]
    return name, ids, None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("suite")
    ap.add_argument("out", nargs="?")
    ap.add_argument("-p", "--pattern", default="test*.py")
    ap.add_argument("--skip", action="append", default=[], help="leave out tests whose id contains this (kept tests); repeatable")
    ap.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    a = ap.parse_args()
    if a.child:
        return child(a.suite.rstrip("/"), a.pattern, a.skip)
    suite = a.suite.rstrip("/")
    a.out = os.path.abspath(a.out)
    mutants = load_mutants(suite)
    t0 = time.monotonic()
    counts = {}
    cost, failed = baseline(suite, a.pattern, a.skip, counts)
    print("selection: %d tests matching %s in %s; %d left out whose id contains one of: %s"
          % (counts["found"], a.pattern, suite, counts["skipped"], ", ".join(a.skip) or "(nothing)"), flush=True)
    print("baseline: %d tests, %d failed, %.0f s; %d mutants" % (len(cost), len(failed), time.monotonic() - t0, len(mutants)), flush=True)
    result = {"suite": suite, "pattern": a.pattern, "skip": a.skip, "cost": cost, "baseline_failed": failed, "kills": {}, "errors": {}}
    with ThreadPoolExecutor(max_workers=int(os.environ.get("MUTATE_JOBS", "3"))) as pool:
        for name, ids, err in pool.map(lambda m: kills(suite, a.pattern, m, a.skip), mutants):
            if ids is not None:
                result["kills"][name] = ids
            if err:
                result["errors"][name] = err
            print("%3d killers  %s%s" % (len(ids or []), name, ("  ERROR " + err) if err else ""), flush=True)
    Path(a.out).write_text(json.dumps(result, indent=1, sort_keys=True))
    log_run({"tool": "killmatrix", "suite": suite, "pattern": a.pattern, "skip": a.skip, "tests": len(cost), "skipped": counts["skipped"],
             "baseline_failed": failed, "mutants": len(mutants), "killed": sorted(m for m, v in result["kills"].items() if v),
             "survived": sorted(m for m, v in result["kills"].items() if not v), "errors": result["errors"], "out": a.out})
    print("wrote %s: %d mutants, %d errors, %.0f s" % (a.out, len(result["kills"]), len(result["errors"]), time.monotonic() - t0))
    return 1 if failed or result["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
