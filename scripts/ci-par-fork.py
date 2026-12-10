#!/usr/bin/env python3
"""Run each test id of a directory in its own process, forked from one process that has already imported unittest and the test modules.

usage: ci-par-fork.py DIR PATTERN PARTS JOBS NAME

The process finds the test ids itself (`unittest discover -s DIR -p PATTERN`, run from DIR), so the test modules are imported once, here, for the
listing and for every child, not once to list and again to run. PARTS is 0 for one process per id, or N for N processes that each run every Nth id one
after another (a part's ids joined by commas: that child runs them as one `python3 -m unittest ID ID...` would). At most JOBS children run at once.

Every id gets the isolation `python3 -m unittest ID` gives (own process, own working-directory state, own exit status), without paying
the interpreter, unittest and test-module imports once per id. A test module may define `ci_par_prepare()`: it runs once, here, after the
imports and before the first fork, so every child inherits what it made (a compiled helper, an install to copy) instead of making its own.
If it raises, the children start without it and make what they need themselves, as they would have.

Prints one JSON object on stdout: {"listed": every id found, "results": [{"name", "rc", "out", "secs", "cpu"}, ...]}
in the order of the groups, where name is the id (PARTS 0) or "NAME [part K of N]", and out is what the child wrote to stdout and stderr, and cpu is its user+system CPU seconds (with its own children's). A listing that fails
or finds nothing prints {"error": TEXT} and exits 1.
"""
import json
import os
import sys
import tempfile
import time
import unittest

_here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _here)
import ci_ids  # noqa: E402  (records test ids when CI_IDS_DIR is set)
sys.path.remove(_here)   # the one just inserted: sys.path is left as it was


def run_child(tid, out_path, ids_dir=None, unit=""):
    """In the child: send stdout and stderr to out_path, run the one id, and exit 0 on success and 1 otherwise."""
    fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.dup2(fd, 1)
    os.dup2(fd, 2)
    os.close(fd)
    rc = 1
    try:
        sys.stdout = os.fdopen(1, "w", closefd=False)
        sys.stderr = os.fdopen(2, "w", closefd=False)
        suite = unittest.TestLoader().loadTestsFromNames(tid.split(","))
        if ids_dir:   # scripts/ci_ids.py: the ids this process was given and what each did
            discovered = list(ci_ids.walk_ids(suite))   # before the run: a suite empties itself as it runs
            resultclass, records = ci_ids.make_recorder()
            result = unittest.TextTestRunner(stream=sys.stderr, verbosity=1, resultclass=resultclass).run(suite)
            ci_ids.write(ids_dir, unit, ["ci-par-fork", tid], discovered, records)
        else:
            result = unittest.TextTestRunner(stream=sys.stderr, verbosity=1).run(suite)
        rc = 0 if result.wasSuccessful() else 1
    except BaseException as e:   # an id that cannot load is a failure, as `python3 -m unittest ID` makes it
        sys.stderr.write(f"{type(e).__name__}: {e}\n")
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(rc)


def use_pyfork_as_python():
    """When CI_PY_FORK_BIN names an executable (scripts/ci-linux.sh's warm python3, built from ci-pyfork-client.c), it becomes sys.executable:
    a test's [sys.executable, ...] calls go through the fork server, as its `python3` calls do (the shim is first on PATH). Else nothing changes."""
    shim = os.environ.get("CI_PY_FORK_BIN", "")
    if shim and os.access(shim, os.X_OK):
        sys.executable = shim


def list_ids(pattern):
    """Every test id `unittest discover` finds from the working directory, in the order it finds them, importing the test modules as it goes."""
    def walk(suite):
        for t in suite:
            if isinstance(t, unittest.TestSuite):
                yield from walk(t)
            else:
                yield t.id()
    return list(walk(unittest.TestLoader().discover(".", pattern=pattern)))


def fail(text):
    json.dump({"error": text}, sys.stdout)
    sys.stdout.flush()
    return 1


def main():
    d, pattern, parts, jobs, name = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4]), sys.argv[5]
    ids_dir = ci_ids.take_dir()   # before any test module is imported: the children (and the tests they run) never see the variable
    use_pyfork_as_python()   # before the imports below: a test module that reads sys.executable at import gets the shim, as the children do
    os.chdir(d)
    sys.path.insert(0, os.getcwd())
    # find the ids, which imports every test module once: the children inherit them
    try:
        listed = list_ids(pattern)
    except BaseException as e:
        return fail(f"could not list tests in {d} ({type(e).__name__}: {e})")
    if not listed:
        return fail(f"could not list tests in {d} (no test found)")
    if parts:   # N processes that each run every Nth id: slow tests spread. A part with no id is left out (an empty part would discover the whole dir)
        dealt = [listed[k::parts] for k in range(parts) if listed[k::parts]]
        groups = [(f"{name} [part {k + 1} of {len(dealt)}]", ",".join(part)) for k, part in enumerate(dealt)]
    else:
        groups = [(i, i) for i in listed]
    jobs = max(1, min(jobs, len(groups))) if groups else 1
    # unittest's own modules are imported above; a module may also prepare something once, before the first fork
    for mod in sorted({t.split(".")[0] for _, group in groups for t in group.split(",")}):
        prepare = getattr(sys.modules.get(mod), "ci_par_prepare", None)
        if callable(prepare):
            try:
                prepare()
            except Exception:   # each child makes what it needs, and reports a failure, as without the hook
                pass
    sys.stdout.flush()
    sys.stderr.flush()
    outdir = tempfile.mkdtemp(prefix="ci-par-fork-")
    pending = list(enumerate(groups))
    running = {}   # pid -> (index, started)
    done = {}
    while pending or running:
        while pending and len(running) < jobs:
            i, (_, group) = pending.pop(0)
            pid = os.fork()
            if pid == 0:
                run_child(group, os.path.join(outdir, str(i)), ids_dir, d)
            running[pid] = (i, time.monotonic())
        pid, status, ru = os.wait4(-1, 0)
        if pid in running:
            i, started = running.pop(pid)
            rc = os.waitstatus_to_exitcode(status)
            with open(os.path.join(outdir, str(i)), encoding="utf-8", errors="replace") as f:
                out = f.read()
            os.unlink(os.path.join(outdir, str(i)))
            done[i] = {"name": groups[i][0], "rc": rc if rc >= 0 else 128 - rc, "out": out, "secs": time.monotonic() - started,
                       "cpu": ru.ru_utime + ru.ru_stime}
    os.rmdir(outdir)
    json.dump({"listed": len(listed), "results": [done[i] for i in range(len(groups))]}, sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
