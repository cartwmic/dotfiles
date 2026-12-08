"""Record which test ids a unittest process discovered and what each one did, as one JSON file per process (the input of scripts/check-test-ids.py).

CI sets CI_IDS_DIR to a folder; scripts/unittest-ids.py, scripts/ci-par-suites.py and scripts/ci-par-fork.py write one sidecar file each into it. Without the
variable nothing is recorded and nothing changes. Each process takes the variable out of its own environment before any test code runs (take_dir), so a test that
starts unittest or ci-par itself (tests/ci-par, tests/hill-climb, tests/ci-main-status) cannot write into the real folder.

A sidecar is {"unit": the suite folder, "argv": how the process was started, "discovered": [ids], "ran": [[id, outcome, reason], ...]}. An id is only unique inside its
suite folder (`discover -s` makes them module-relative), so check-test-ids.py keys every id as `unit::id`.
"""
import json
import os
import time
import unittest

ENV = "CI_IDS_DIR"


def take_dir():
    """The folder to write sidecars to (or None), and remove the variable from this process's environment so test code and its children never see it."""
    return os.environ.pop(ENV, None) or None


def walk_ids(suite):
    """Every test id in a (nested) TestSuite, in order."""
    for t in suite:
        if isinstance(t, unittest.TestSuite):
            yield from walk_ids(t)
        else:
            yield t.id()


class Program(unittest.TestProgram):
    """unittest.main's class, noting the discovered ids first: a TestSuite empties itself as it runs, so they cannot be read afterwards."""
    discovered = ()

    def runTests(self):
        self.discovered = list(walk_ids(self.test))
        super().runTests()


def make_recorder(base=unittest.TextTestResult):
    """(result class, records): the class is `base` plus a note of each test's outcome in the list `records` as (id, outcome, reason)."""
    records = []

    class Recorder(base):
        def addSuccess(self, test):
            super().addSuccess(test)
            records.append((test.id(), "ok", ""))

        def addSkip(self, test, reason):
            super().addSkip(test, reason)
            records.append((test.id(), "skipped", str(reason)))

        def addFailure(self, test, err):
            super().addFailure(test, err)
            records.append((test.id(), "failure", ""))

        def addError(self, test, err):
            super().addError(test, err)
            records.append((test.id(), "error", ""))

        def addExpectedFailure(self, test, err):
            super().addExpectedFailure(test, err)
            records.append((test.id(), "expected-failure", ""))

        def addUnexpectedSuccess(self, test):
            super().addUnexpectedSuccess(test)
            records.append((test.id(), "unexpected-success", ""))

    return Recorder, records


def write(ids_dir, unit, argv, discovered, records):
    """One sidecar file in ids_dir, written under a temporary name and renamed, so a reader never sees half of it."""
    os.makedirs(ids_dir, exist_ok=True)
    name = f"{os.getpid()}-{time.monotonic_ns()}.json"
    tmp = os.path.join(ids_dir, "." + name)
    with open(tmp, "w") as f:
        json.dump({"unit": unit, "argv": list(argv), "discovered": list(discovered), "ran": [list(r) for r in records]}, f)
    os.rename(tmp, os.path.join(ids_dir, name))
