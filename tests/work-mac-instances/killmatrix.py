#!/usr/bin/env python3
"""Kill table for the work-mac-instances tests: which test ids fail under each mutant of mutate.py, plus each test's cost unmutated.

    python3 tests/work-mac-instances/killmatrix.py OUT.json      (macOS only, as the suite is; MUTATE_JOBS parallel runs, default 3)

OUT.json: {"cost": {test_id: [wall_s, child_cpu_s]}, "baseline_failed": [...], "kills": {mutant_name: [test_id, ...]}, "errors": {...}}
Every test runs under every mutant (no -f), so a mutant's list is every test that kills it, not only the first.
"""
import json
import os
import re
import resource
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import mutate  # noqa: E402

FAILED = re.compile(r"^(?:FAIL|ERROR): (\w+) \(([\w.]+)\)", re.M)


def baseline():
    """Run the suite once in this process, unmutated, timing each test (wall, and cpu of the child processes it waited for)."""
    os.chdir(HERE)
    cost, failed = {}, []

    class Timed(unittest.TextTestResult):
        def startTest(self, test):
            self._t = (time.monotonic(), resource.getrusage(resource.RUSAGE_CHILDREN))
            super().startTest(test)

        def stopTest(self, test):
            w0, r0 = self._t
            r1 = resource.getrusage(resource.RUSAGE_CHILDREN)
            cost[test.id()] = [round(time.monotonic() - w0, 3), round((r1.ru_utime - r0.ru_utime) + (r1.ru_stime - r0.ru_stime), 3)]
            super().stopTest(test)

    suite = unittest.TestLoader().loadTestsFromName("test_work_mac_instances")
    res = unittest.TextTestRunner(resultclass=Timed, verbosity=0, stream=open(os.devnull, "w")).run(suite)
    failed = [t.id() for t, _ in res.failures + res.errors]
    return cost, failed


def kills(item):
    prop, name, old, new = item
    text = mutate.SCRIPT.read_text()
    if text.count(old) != 1:
        return name, None, "pattern found %d times" % text.count(old)
    with tempfile.TemporaryDirectory() as d:
        mutant = Path(d) / "work-mac-instances.sh"
        mutant.write_text(text.replace(old, new))
        env = dict(os.environ, WORK_MAC_SCRIPT=str(mutant))
        r = subprocess.run([sys.executable, "-m", "unittest", "test_work_mac_instances"], cwd=str(HERE), env=env, capture_output=True,
                           text=True, timeout=1800)
    # "FAIL: meth (module.Class.meth)" on Python 3.11+, "(module.Class)" before
    ids = sorted({cls if cls.endswith("." + meth) else "%s.%s" % (cls, meth) for meth, cls in FAILED.findall(r.stderr)})
    if r.returncode != 0 and not ids:
        return name, ids, "suite failed with no test named: " + r.stderr[-300:]
    return name, ids, None


def main():
    out = Path(sys.argv[1])
    t0 = time.monotonic()
    cost, failed = baseline()
    print("baseline: %d tests, %d failed, %.0f s" % (len(cost), len(failed), time.monotonic() - t0), flush=True)
    result = {"cost": cost, "baseline_failed": failed, "kills": {}, "errors": {}}
    with ThreadPoolExecutor(max_workers=int(os.environ.get("MUTATE_JOBS", "3"))) as pool:
        for name, ids, err in pool.map(kills, mutate.MUTATIONS):
            if ids is not None:
                result["kills"][name] = ids
            if err:
                result["errors"][name] = err
            print("%3d killers  %s%s" % (len(ids or []), name, ("  ERROR " + err) if err else ""), flush=True)
    out.write_text(json.dumps(result, indent=1, sort_keys=True))
    print("wrote %s: %d mutants, %d errors, %.0f s" % (out, len(result["kills"]), len(result["errors"]), time.monotonic() - t0))


if __name__ == "__main__":
    main()
