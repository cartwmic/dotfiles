#!/usr/bin/env python3
"""Per-step check for the macOS mise-tests climb. Runs only in a kgate pod (it is a Linux proxy for the GitHub macOS run).

Runs every suite the mise-tests job runs, four at a time, with sys.platform and uname faked to Darwin so the macOS-only tests that can run on
Linux do. Prints the total CPU-seconds of all the test processes (the score), the tests run and the failures. Milestones are the real run on
the GitHub macOS runner, not this.
Usage (from the repo root): run-and-wake -- kgate --cpu 4 -- python3 .hill-climb/mac-tests/check/score.py
"""
import concurrent.futures as cf
import os
import re
import resource
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
SUITES = ["mise", "instances", "work-mac-instances", "launchd-reload", "spotlight-workshop", "agent-scratch", "agent-events", "profiles",
          "t3-hub", "hub", "pnpm-store", "agent-browser", "agent-docker"]
SLOW_FIRST = ["agent-browser", "work-mac-instances", "t3-hub", "instances", "agent-events", "hub", "profiles", "mise", "agent-scratch"]

if not os.environ.get("KGATE_OUT"):
    sys.stderr.write("score.py: refusing to run off a kgate pod. Run: cd %s && run-and-wake -- kgate --cpu 4 -- python3 %s\n" % (ROOT, Path(__file__).relative_to(ROOT)))
    sys.exit(2)


def run(suite):
    env = dict(os.environ, PATH=str(HERE / "fakedarwin/bin") + os.pathsep + os.environ["PATH"], PYTHONPATH=str(HERE / "fakedarwin"), PYTHONDONTWRITEBYTECODE="1")
    p = subprocess.run(["python3", "-m", "unittest", "discover", "-s", "tests/" + suite], cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=900)
    text = p.stderr + p.stdout
    ran = re.findall(r"^Ran (\d+) test", text, re.M)
    failed = sorted(set(re.findall(r"^(?:FAIL|ERROR): (.+)$", text, re.M)))
    return suite, int(ran[-1]) if ran else 0, failed


def main():
    t = time.time()
    order = SLOW_FIRST + [s for s in SUITES if s not in SLOW_FIRST]
    ran = failed = 0
    with cf.ThreadPoolExecutor(4) as ex:
        for suite, n, f in ex.map(run, order):
            ran += n
            failed += len(f)
            print("SUITE %s ran=%d failed=%d %s" % (suite, n, len(f), "; ".join(f)[:300]))
    u = resource.getrusage(resource.RUSAGE_CHILDREN)
    cpu = u.ru_utime + u.ru_stime
    print("TOTAL ran=%d failed=%d wall=%.1f cpu=%.1f" % (ran, failed, time.time() - t, cpu))


main()
