#!/usr/bin/env python3
"""Run whole unittest suites, each in its own process forked from one process that has already started Python and imported unittest.

usage: ci-par-suites.py JOBS SUITE[:PATTERN]...

Each SUITE[:PATTERN] runs as `python3 -m unittest discover -s SUITE -v [-p PATTERN]` would, from the current directory, in its own
forked child: its own process, working directory, environment and exit status, as a new interpreter would give it (with CI_PY_FORK_BIN set,
its sys.executable is that warm python3: use_pyfork_as_python), without paying the
interpreter start and unittest's imports once per suite (about 0.1 CPU-s each). Nothing a suite does reaches another suite: every child
is a copy of this parent, which runs no test code.

The parent must hand each child the state a new `python3 -m unittest` would start with. The leak guard checks it in every child before
the suite runs: the environment and working directory are the ones this process started with (agent-kit's shared-pool guard), no
temporary-directory choice is cached (tempfile.tempdir is None, so a suite's TMPDIR is read as in a new process), and sys.path starts
with the working directory, as `-m` puts it. A child that finds the state changed fails with "a forked suite must start as a new
`python3 -m unittest` would", and so does its suite.

JOBS children run at once, in the order given. A suite that mostly waits uses a fraction of its CPU, so a pool of JOBS of them leaves CPUs idle:
when this pod's own CPU use (its cgroup's cpu.stat, else the machine's busy time in /proc/stat) over the last tick is half a CPU or more below JOBS,
one more child starts, at most one a tick and at most 2 x JOBS at once (class Admission). Where neither counter can be read there are never more than JOBS.
CI_PAR_HOLD_UNTIL=SPEC=DONEFILE:LOGFILE (an environment variable, so no flag of ci-par.py changes) holds one suite back: SPEC does not start until DONEFILE exists
(the pool looks at it on every tick, no timer waits on it). DONEFILE holds the exit code of the step it stands for (scripts/ci-linux.sh's Chromium warm-up).
Code 0: SPEC starts as any other. Any other code, or content that is not a number: SPEC fails without running, with LOGFILE's text as its output, so a warm-up that
failed shows as the suite's failure, not a hang and not a skip. Every other suite starts at once.
Prints one JSON list on stdout, in the order of the suites:
{"suite", "rc", "out", "secs", "cpu"}, where out is what `python3 -m unittest discover ... -v` would have printed, and cpu is the
child's user+system CPU seconds with its own children's. The parent's own start and imports are paid once for all the suites.
"""
import json
import os
import select
import sys
import tempfile  # importing caches nothing; leaks() below checks tempfile.tempdir is still None
import time
import unittest   # with unittest.main and the loader and runner: what `-m unittest` imports before it runs, paid here once

_here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _here)
import ci_ids  # noqa: E402  (records test ids when CI_IDS_DIR is set)
sys.path.remove(_here)   # the one just inserted: sys.path is left as it was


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
TICK = 0.25   # seconds: how often the pool looks at the CPU use, and the shortest window one reading covers
IDLE_TO_ADMIT = 0.5   # CPUs below JOBS that the pod must have been using for one more suite to start (1.0 left 9 of 10 busy)


def cpu_seconds(cgroup="/sys/fs/cgroup", own="/proc/self/cgroup", stat="/proc/stat"):
    """The CPU seconds this pod's cgroup has used so far (cgroup v2 cpu.stat usage_usec, the counter behind kgate's `cpu` line). Where that cannot be
    read (a hosted VM, a cgroup v1 host), the CPU seconds the machine has been busy: /proc/stat's user, nice, system, irq, softirq and steal ticks,
    not idle or iowait. None when neither can be read."""
    try:
        with open(own) as f:
            rel = next(line.strip().split(":", 2)[2] for line in f if line.startswith("0::"))
        with open(os.path.join(cgroup, rel.lstrip("/"), "cpu.stat")) as f:
            return int(next(line.split()[1] for line in f if line.startswith("usage_usec "))) / 1e6
    except (OSError, StopIteration, ValueError, IndexError):
        pass
    try:
        with open(stat) as f:
            fields = next(line.split() for line in f if line.startswith("cpu "))
        user, nice, system, _idle, _iowait, irq, softirq, steal = (int(v) for v in fields[1:9])
        return (user + nice + system + irq + softirq + steal) / os.sysconf("SC_CLK_TCK")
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


HOLD_ENV = "CI_PAR_HOLD_UNTIL"


def parse_hold(value):
    """`SPEC=DONEFILE:LOGFILE` -> (SPEC, DONEFILE, LOGFILE); ValueError on any other form."""
    spec, sep, rest = value.partition("=")
    done, sep2, log = rest.partition(":")
    if not (sep and sep2 and spec and done and log):
        raise ValueError(f"{HOLD_ENV} wants SPEC=DONEFILE:LOGFILE, got {value!r}")
    return spec, done, log


def hold_state(done_path):
    """None while DONEFILE does not exist; else the exit code in it (an int), or -1 when the content is not a number."""
    try:
        with open(done_path) as f:
            text = f.read().strip()
    except FileNotFoundError:
        return None
    return int(text) if text.lstrip("-").isdigit() else -1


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


def use_pyfork_as_python():
    """When CI_PY_FORK_BIN names an executable (scripts/ci-linux.sh's warm python3, built from ci-pyfork-client.c), it becomes sys.executable:
    a suite's [sys.executable, ...] calls go through the fork server, as its `python3` calls do (the shim is first on PATH). Else nothing changes."""
    shim = os.environ.get("CI_PY_FORK_BIN", "")
    if shim and os.access(shim, os.X_OK):
        sys.executable = shim


def child_argv(spec):
    suite, _, pattern = spec.partition(":")
    return [sys.executable + " -m unittest", "discover", "-s", suite, "-v"] + (["-p", pattern] if pattern else [])


def run_suite(spec, out_path, resultclass=None, ids_dir=None):
    """In the child: send stdout and stderr to out_path, run the suite as `python3 -m unittest discover` would, and exit with its status.
    resultclass, if given, is the TextTestResult subclass the runner uses (the climb check records each test id's outcome with it).
    ids_dir, if given, is where this suite's discovered and run ids go (scripts/ci_ids.py; scripts/check-test-ids.py reads them)."""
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
            use_pyfork_as_python()
            sys.path[0:1] = [START_CWD]   # `-m` puts the working directory first, where this script's folder was
            sys.argv = child_argv(spec)
            records = None
            if ids_dir and resultclass is None:
                resultclass, records = ci_ids.make_recorder()
            os.environ.pop(HOLD_ENV, None)
            os.environ.pop(ci_ids.ENV, None)   # after leaks(): no test code, and no process it starts, may write into the real ids folder
            runner = type("Runner", (unittest.TextTestRunner,), {"resultclass": resultclass}) if resultclass else None   # a class: unittest.main passes it -v
            prog = (ci_ids.Program if records is not None else unittest.TestProgram)(module=None, argv=sys.argv, testRunner=runner, exit=False)
            rc = 0 if prog.result.wasSuccessful() else 1
            if records is not None:
                ci_ids.write(ids_dir, spec.partition(":")[0], sys.argv, prog.discovered, records)
    except SystemExit as e:   # unittest's own exit (an argument error): its code, as the new process would exit
        rc = e.code if isinstance(e.code, int) else 1
    except BaseException as e:   # anything else is a failure, as a crash of `python3 -m unittest` would be
        sys.stderr.write(f"{type(e).__name__}: {e}\n")
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(rc)


def main():
    jobs, specs = int(sys.argv[1]), sys.argv[2:]
    sys.stdout.flush()
    sys.stderr.flush()
    # the output files live in a folder made with os.mkdir, not tempfile: tempfile would cache its choice of folder in every child
    outdir = os.path.join(os.environ.get("TMPDIR") or "/tmp", f"ci-par-suites-{os.getpid()}-{time.monotonic_ns()}")
    os.mkdir(outdir, 0o700)
    if len(specs) >= 8:
        _preimport_stdlib()
    pending = list(enumerate(specs))
    hold = parse_hold(os.environ[HOLD_ENV]) if os.environ.get(HOLD_ENV) else None
    if hold and hold[0] not in specs:
        raise SystemExit(f"{HOLD_ENV} names {hold[0]!r}, which is not among the suites: a stale name must not leave a suite out")
    running = {}   # pid -> (index, started)
    pidfds = {}   # pid -> a descriptor that becomes readable when the child exits: the wait sleeps on them, and wakes every TICK to look at the CPU use
    done = {}
    ids_dir = os.environ.get(ci_ids.ENV) or None   # read, not taken: each child removes it after leaks() has compared its environment with START_ENV
    admission = Admission(jobs)
    can_watch = hasattr(os, "pidfd_open")
    while pending or running:
        admission.read()
        while pending:
            k = 0   # the first suite that may start now: a held one is passed over until its done-file exists
            if hold:
                while k < len(pending) and specs[pending[k][0]] == hold[0] and hold_state(hold[1]) is None:
                    k += 1
            if k == len(pending) or not (admission.may_start(len(running)) if can_watch else len(running) < jobs):
                break
            i, spec = pending.pop(k)
            if hold and spec == hold[0] and hold_state(hold[1]) != 0:
                try:
                    with open(hold[2], encoding="utf-8", errors="replace") as f:
                        log = f.read()
                except OSError as e:
                    log = f"(no log: {e})"
                done[i] = {"suite": spec, "rc": 1, "secs": 0.0, "cpu": 0.0,
                           "out": f"{spec} did not run: the step it waits for ended with code {hold_state(hold[1])} (see {hold[2]}):\n{log}"}
                continue
            pid = os.fork()
            if pid == 0:
                for fd in pidfds.values():   # the other children's descriptors are not this suite's
                    os.close(fd)
                run_suite(spec, os.path.join(outdir, str(i)), ids_dir=ids_dir)
            running[pid] = (i, time.monotonic())
            if can_watch:
                pidfds[pid] = os.pidfd_open(pid)
        if can_watch:
            select.select(list(pidfds.values()), [], [], TICK if pending or not running else None)
            reaped = []
            while True:
                try:
                    pid, status, ru = os.wait4(-1, os.WNOHANG)
                except ChildProcessError:
                    break
                if not pid:
                    break
                reaped.append((pid, status, ru))
        elif running:
            reaped = [os.wait4(-1, 0)]
        else:   # only a held suite is left: look again next tick
            time.sleep(TICK)
            reaped = []
        for pid, status, ru in reaped:
            if pid in running:
                if pid in pidfds:
                    os.close(pidfds.pop(pid))
                i, started = running.pop(pid)
                rc = os.waitstatus_to_exitcode(status)
                with open(os.path.join(outdir, str(i)), encoding="utf-8", errors="replace") as f:
                    out = f.read()
                os.unlink(os.path.join(outdir, str(i)))
                done[i] = {"suite": specs[i], "rc": rc if rc >= 0 else 128 - rc, "out": out, "secs": time.monotonic() - started,
                           "cpu": ru.ru_utime + ru.ru_stime}
    os.rmdir(outdir)
    json.dump([done[i] for i in range(len(specs))], sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
