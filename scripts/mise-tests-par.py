#!/usr/bin/env python3
"""Run the macOS suites of job `mise-tests` at once, one unittest process per command line on stdin, MISE_TESTS_JOBS at a time (default: the CPUs).

usage: scripts/mise-tests-par.py < commands.txt      one shell command per line, slowest first (a worker takes the next line when it is free)
Prints each command's whole output as one group when it ends, then a table (seconds, exit code). Exits 1 if any command exited non-zero.
Each suite already keeps its state in its own scratch HOME or temp dir, so the suites do not share anything on disk.
"""
import concurrent.futures as cf
import os
import subprocess
import sys
import time


def run(cmd):
    t = time.time()
    p = subprocess.run(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    return cmd, p.returncode, time.time() - t, p.stdout


def main():
    cmds = [line.strip() for line in sys.stdin if line.strip()]
    jobs = int(os.environ.get("MISE_TESTS_JOBS") or os.cpu_count() or 2)
    t0 = time.time()
    rows = []
    with cf.ThreadPoolExecutor(jobs) as ex:
        futs = [ex.submit(run, c) for c in cmds]
        for f in cf.as_completed(futs):
            cmd, rc, secs, out = f.result()
            print("::group::%s (exit %d, %.0f s)" % (cmd, rc, secs))
            print(out, end="" if out.endswith("\n") else "\n")
            print("::endgroup::", flush=True)
            rows.append((secs, rc, cmd))
    print("--- %d suites, %d at a time, %.0f s wall" % (len(cmds), jobs, time.time() - t0))
    for secs, rc, cmd in sorted(rows, reverse=True):
        print("%6.0f s  exit %d  %s" % (secs, rc, cmd))
    sys.exit(1 if any(rc for _, rc, _ in rows) else 0)


main()
