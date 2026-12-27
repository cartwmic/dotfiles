#!/usr/bin/env python3
"""Run whole unittest suites, each in its own process forked from one process that has already started Python and imported unittest.

usage: ci-par-suites.py JOBS [--packed=DIR]... SUITE[:PATTERN]...

Each SUITE[:PATTERN] runs as `python3 -m unittest discover -s SUITE -v [-p PATTERN]` would, from the current directory, in its own
forked child: its own process, working directory, environment and exit status, as a new interpreter would give it, without paying the
interpreter start and unittest's imports once per suite (about 0.1 CPU-s each). Nothing a suite does reaches another suite: every child
is a copy of this parent, which runs no test code.

The parent must hand each child the state a new `python3 -m unittest` would start with. The leak guard checks it in every child before
the suite runs: the environment and working directory are the ones this process started with (agent-kit's shared-pool guard), no
temporary-directory choice is cached (tempfile.tempdir is None, so a suite's TMPDIR is read as in a new process), and sys.path starts
with the working directory, as `-m` puts it. A child that finds the state changed fails with "a forked suite must start as a new
`python3 -m unittest` would", and so does its suite.

JOBS children run at once, in the order given. A suite that mostly waits uses a fraction of its CPU, so a pool of JOBS of them leaves CPUs idle:
when this pod's own CPU use (its cgroup's cpu.stat) over the last tick is half a CPU or more below JOBS, one more child starts, at most
one a tick and at most 2 x JOBS at once (class Admission). Where the counter cannot be read there are never more than JOBS.
The files of a packed directory occupy at most min(JOBS, 4) slots together. Other suites can still use spare capacity.
Prints one JSON list on stdout, in the order of the suites:
{"suite", "ids", "rc", "out", "secs", "cpu", "start", "end"}, where ids are the test ids found in the suite before it ran and out is what `python3 -m unittest discover ... -v` would have printed, and cpu is the
child's user+system CPU seconds with its own children's. start and end are when the child started and when its result was read, on
time.monotonic(), a clock every process on the machine shares (scripts/ci-par.py uses them to time a measured suite). The parent's own start and imports are paid once for all the suites.
"""
import json
import os
import select
import sys
import tempfile  # importing caches nothing; leaks() below checks tempfile.tempdir is still None
import time
import unittest   # with unittest.main and the loader and runner: what `-m unittest` imports before it runs, paid here once


def _preimport_stdlib():
    """Pre-import common stdlib modules before forking on multi-suite CI runs, skipped for tiny test runs."""
    import argparse  # noqa: F401
    import contextlib  # noqa: F401
    import csv  # noqa: F401
    import dataclasses  # noqa: F401
    import datetime  # noqa: F401
    import functools  # noqa: F401
    import glob  # noqa: F401
    import hashlib  # noqa: F401
    import http.server  # noqa: F401
    import importlib.machinery  # noqa: F401
    import importlib.util  # noqa: F401
    import inspect  # noqa: F401
    import io  # noqa: F401
    import pathlib  # noqa: F401
    import re  # noqa: F401
    import shutil  # noqa: F401
    import signal  # noqa: F401
    import socket  # noqa: F401
    import sqlite3  # noqa: F401
    import stat  # noqa: F401
    import subprocess  # noqa: F401
    import tarfile  # noqa: F401
    import textwrap  # noqa: F401
    import threading  # noqa: F401
    import tomllib  # noqa: F401
    import unittest.mock  # noqa: F401
    import urllib.request  # noqa: F401

START_ENV = dict(os.environ)
START_CWD = os.getcwd()
IDFILES = {}   # a SUITE:FILE spec -> the file of test ids it runs, one id a line (set by --ids=SPEC=FILE): run by name, with an event per id
IDS_SUFFIX = ".ids"   # the ids a suite's child found, one a line, written beside its output before the first test runs
EVENTS_SUFFIX = ".events"   # the child's record of each id's outcome, written beside its output, read back by the parent
TICK = 0.25   # seconds: how often the pool looks at the CPU use, and the shortest window one reading covers
IDLE_TO_ADMIT = 0.5   # CPUs below JOBS that the pod must have been using for one more suite to start (1.0 left 9 of 10 busy)


def cpu_seconds(cgroup="/sys/fs/cgroup", own="/proc/self/cgroup"):
    """The CPU seconds this pod's cgroup has used so far (cgroup v2 cpu.stat usage_usec, the counter behind kgate's `cpu` line), or None when it cannot be read."""
    try:
        with open(own) as f:
            rel = next(line.strip().split(":", 2)[2] for line in f if line.startswith("0::"))
        with open(os.path.join(cgroup, rel.lstrip("/"), "cpu.stat")) as f:
            return int(next(line.split()[1] for line in f if line.startswith("usage_usec "))) / 1e6
    except (OSError, StopIteration, ValueError, IndexError):
        return None


class Admission:
    """When may another suite start? Always while fewer than `jobs` run. Beyond that, one at a time, up to `2 * jobs`, when the CPU
    use over the last TICK or longer was at least IDLE_TO_ADMIT CPUs below `jobs`, and not twice on the same reading, so a new suite's
    CPU shows in the next reading before the next one is let in. `usage` returns CPU seconds so far (or None: never beyond `jobs`) and
    `clock` seconds; both are injected."""

    def __init__(self, jobs, usage=None, clock=time.monotonic):
        self.jobs, self.cap, self.usage, self.clock = jobs, 2 * jobs, usage or cpu_seconds, clock
        self.idle = None   # CPUs idle over the last reading, or None before the first one
        self.fresh = False   # a reading no extra suite has been admitted on yet
        self.last = (clock(), self.usage())

    def read(self):
        now, used = self.clock(), self.usage()
        before, was = self.last
        if used is None or was is None:
            self.idle = None
            self.last = (now, used)
        elif now - before >= TICK:
            self.idle, self.fresh, self.last = self.jobs - (used - was) / (now - before), True, (now, used)

    def may_start(self, running):
        if running < self.jobs:
            return True
        if running >= self.cap or not self.fresh or self.idle is None or self.idle < IDLE_TO_ADMIT:
            return False
        self.fresh = False
        return True


def leaks():
    """What differs, in this child, from the state a new `python3 -m unittest` started in START_CWD would have."""
    found = []
    if dict(os.environ) != START_ENV:
        names = sorted(set(os.environ) ^ set(START_ENV) | {k for k in START_ENV if k in os.environ and os.environ[k] != START_ENV[k]})
        found.append("environment changed: " + ", ".join(names))
    if os.getcwd() != START_CWD:
        found.append(f"working directory changed: {START_CWD} -> {os.getcwd()}")
    import tempfile   # imported here, after the check would see a cached choice: importing it caches nothing
    if tempfile.tempdir is not None:
        found.append(f"tempfile.tempdir is cached ({tempfile.tempdir}): a suite's own TMPDIR would be ignored")
    return found


def child_argv(spec):
    suite, _, pattern = spec.partition(":")
    return [sys.executable + " -m unittest", "discover", "-s", suite, "-v"] + (["-p", pattern] if pattern else [])


def event_result(events):
    class EventResult(unittest.TextTestResult):
        def _record(self, test, outcome):
            events.write(json.dumps([test.id(), outcome]) + "\n")
            events.flush()

        def addSuccess(self, test):
            super().addSuccess(test)
            self._record(test, "ok")

        def addFailure(self, test, err):
            super().addFailure(test, err)
            self._record(test, "failure")

        def addError(self, test, err):
            super().addError(test, err)
            self._record(test, "error")

        def addSkip(self, test, reason):
            super().addSkip(test, reason)
            self._record(test, "skip")

        def addExpectedFailure(self, test, err):
            super().addExpectedFailure(test, err)
            self._record(test, "expected-failure")

        def addUnexpectedSuccess(self, test):
            super().addUnexpectedSuccess(test)
            self._record(test, "unexpected-success")

    return EventResult


def run_listed(spec, out_path):
    """In the child: run the ids in IDFILES[spec] by name, from the suite directory as discover would put it on sys.path. Each id's outcome is
    written to out_path + EVENTS_SUFFIX as it happens, so a test the child never reached has no event. Returns 0 only when every run id passed."""
    suite_dir = spec.partition(":")[0]
    with open(IDFILES[spec], encoding="utf-8") as f:
        names = [line.strip() for line in f if line.strip()]
    sys.path.insert(0, os.path.join(START_CWD, suite_dir))
    events = open(out_path + EVENTS_SUFFIX, "w", encoding="utf-8")

    result = unittest.TextTestRunner(verbosity=2, resultclass=event_result(events)).run(unittest.TestLoader().loadTestsFromNames(names))
    events.close()
    return 0 if result.wasSuccessful() else 1


def test_ids(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from test_ids(test)
        else:
            yield test.id()


def run_suite(spec, out_path, resultclass=None):
    """In the child: send stdout and stderr to out_path, run the suite as `python3 -m unittest discover` would, and exit with its status.
    resultclass, if given, is the TextTestResult subclass the runner uses (the climb check records each test id's outcome with it)."""
    fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.dup2(fd, 1)
    os.dup2(fd, 2)
    os.close(fd)
    rc = 1
    try:
        sys.stdout = os.fdopen(1, "w", closefd=False)
        sys.stderr = os.fdopen(2, "w", closefd=False)
        found = leaks()
        if found:
            sys.stderr.write("a forked suite must start as a new `python3 -m unittest` would:\n  " + "\n  ".join(found) + "\n")
        else:
            sys.path[0:1] = [START_CWD]   # `-m` puts the working directory first, where this script's folder was
            if spec in IDFILES:
                rc = run_listed(spec, out_path)
            else:
                sys.argv = child_argv(spec)

                class Runner(unittest.TextTestRunner):   # a class: unittest.main passes it -v
                    def run(self, test):
                        with open(out_path + IDS_SUFFIX, "w", encoding="utf-8") as f:
                            f.writelines(tid + "\n" for tid in test_ids(test))
                        if spec in ("tests/run-and-wake", "tests/le-verify-clean", "tests/omarchy-remote-unlock") and resultclass is None:
                            with open(out_path + EVENTS_SUFFIX, "w", encoding="utf-8") as events:
                                self.resultclass = event_result(events)
                                return super().run(test)
                        result = super().run(test)
                        if result.skipped:
                            with open(out_path + EVENTS_SUFFIX, "w", encoding="utf-8") as f:
                                for case, _ in result.skipped:
                                    f.write(json.dumps([case.id(), "skip"]) + "\n")
                        return result

                Runner.resultclass = resultclass or Runner.resultclass
                unittest.main(module=None, argv=sys.argv, testRunner=Runner)  # preserve unittest exit 5 for empty discovery
    except SystemExit as e:   # unittest's own exit: its code, as the new process would exit
        rc = e.code if isinstance(e.code, int) else 1
    except BaseException as e:   # anything else is a failure, as a crash of `python3 -m unittest` would be
        sys.stderr.write(f"{type(e).__name__}: {e}\n")
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(rc)


def main():
    jobs, specs = int(sys.argv[1]), sys.argv[2:]
    packed = set()
    while specs and specs[0].startswith(("--packed=", "--ids=")):
        arg = specs.pop(0)
        if arg.startswith("--packed="):
            packed.add(arg.split("=", 1)[1])
        else:   # --ids=SUITE:FILE=IDFILE: this spec runs the ids in IDFILES, one per line, and records each outcome
            spec, _, idfile = arg[len("--ids="):].partition("=")
            IDFILES[spec] = idfile
    groups = [spec.partition(":")[0] for spec in specs]
    sys.stdout.flush()
    sys.stderr.flush()
    # the output files live in a folder made with os.mkdir, not tempfile: tempfile would cache its choice of folder in every child
    outdir = os.path.join(os.environ.get("TMPDIR") or "/tmp", f"ci-par-suites-{os.getpid()}-{time.monotonic_ns()}")
    os.mkdir(outdir, 0o700)

    def out_file(i):   # named for its suite: scripts/ci-package-stand-ins.sh reads the caller's name from it
        return os.path.join(outdir, f"{i}.{specs[i].replace('/', '=')}")

    if len(specs) >= 8:
        _preimport_stdlib()
    pending = list(enumerate(specs))
    running = {}   # pid -> (index, started)
    pidfds = {}   # pid -> a descriptor that becomes readable when the child exits: the wait sleeps on them, and wakes every TICK to look at the CPU use
    done = {}
    admission = Admission(jobs)
    can_watch = hasattr(os, "pidfd_open")
    while pending or running:
        admission.read()
        while pending and (admission.may_start(len(running)) if can_watch else len(running) < jobs):
            # Skip a full directory without holding up unrelated suites in the same pool.
            slot = 0
            if packed:
                active = [groups[i] for i, _ in running.values()]
                full = {d for d in packed if active.count(d) >= min(jobs, 4)}
                if full:
                    slot = next((k for k, (i, _) in enumerate(pending) if groups[i] not in full), None)
                    if slot is None:
                        break
            i, spec = pending.pop(slot)
            pid = os.fork()
            if pid == 0:
                for fd in pidfds.values():   # the other children's descriptors are not this suite's
                    os.close(fd)
                run_suite(spec, out_file(i))
            running[pid] = (i, time.monotonic())
            if can_watch:
                pidfds[pid] = os.pidfd_open(pid)
        if can_watch:
            select.select(list(pidfds.values()), [], [], TICK if pending else None)
            reaped = []
            while True:
                try:
                    pid, status, ru = os.wait4(-1, os.WNOHANG)
                except ChildProcessError:
                    break
                if not pid:
                    break
                reaped.append((pid, status, ru))
        else:
            reaped = [os.wait4(-1, 0)]
        for pid, status, ru in reaped:
            if pid in running:
                if pid in pidfds:
                    os.close(pidfds.pop(pid))
                i, started = running.pop(pid)
                rc = os.waitstatus_to_exitcode(status)
                with open(out_file(i), encoding="utf-8", errors="replace") as f:
                    out = f.read()
                os.unlink(out_file(i))
                ended = time.monotonic()
                done[i] = {"suite": specs[i], "rc": rc if rc >= 0 else 128 - rc, "out": out, "secs": ended - started,
                           "cpu": ru.ru_utime + ru.ru_stime, "start": started, "end": ended}
                if os.path.exists(out_file(i) + IDS_SUFFIX):
                    with open(out_file(i) + IDS_SUFFIX, encoding="utf-8") as f:
                        done[i]["ids"] = f.read().splitlines()
                    os.unlink(out_file(i) + IDS_SUFFIX)
                if specs[i] in IDFILES or os.path.exists(out_file(i) + EVENTS_SUFFIX):
                    events_path = out_file(i) + EVENTS_SUFFIX
                    events = []
                    if os.path.exists(events_path):
                        with open(events_path, encoding="utf-8", errors="replace") as f:
                            for line in f:
                                try:
                                    events.append(json.loads(line))
                                except ValueError:
                                    pass
                        os.unlink(events_path)
                    done[i]["events"] = events
    os.rmdir(outdir)
    json.dump([done[i] for i in range(len(specs))], sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
