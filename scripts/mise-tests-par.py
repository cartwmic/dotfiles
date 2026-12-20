#!/usr/bin/env python3
"""Run the macOS suites of job `mise-tests` at once, one unittest process per command line on stdin, MISE_TESTS_JOBS at a time (default: the CPUs; most of these tests wait, so the job sets more).

usage: scripts/mise-tests-par.py < commands.txt      one shell command per line, slowest first (a worker takes the next line when it is free)
       scripts/mise-tests-par.py --work-mac-golden SHARD < work-mac.jsonl   select this runner's expected records
Prints each command's whole output as one group when it ends, then a table (seconds, exit code). Exits 1 if any command exited non-zero.
Each suite already keeps its state in its own scratch HOME or temp dir, so the suites do not share anything on disk.
"""
import concurrent.futures as cf
import json
import os
import re
import shutil
import subprocess
import sys
import time


TIME = shutil.which("time") if os.path.exists("/usr/bin/time") else None


def run(cmd):
    """Returns (command, exit code, seconds, output, CPU seconds or None). /usr/bin/time -p adds its real, user and sys lines at the end
    of the output; all three are cut, so a command's group holds only what the command printed."""
    t = time.time()
    argv = [TIME, "-p", "sh", "-c", cmd] if TIME else cmd
    p = subprocess.run(argv, shell=not TIME, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
    out, cpu = p.stdout, None
    m = re.search(r"^(?:real [\d.]+\n)?user ([\d.]+)\nsys ([\d.]+)\n\Z", out, re.M)
    if m:
        cpu = float(m.group(1)) + float(m.group(2))
        out = out[:m.start()]
    return cmd, p.returncode, time.time() - t, out, cpu


def work_mac_shard(classes):
    """Move two long classes and their golden records together to the lightest runner."""
    return "4" if {"DerivedFromTheLiveUnitTests", "ApplyAndCompareTests"}.intersection(classes) else "1"


def mac_shard(cmd):
    """The work-mode golden remains on runner 2."""
    words = cmd.split()
    suite = words[words.index("-s") + 1]
    if suite == "tests/work-mac-instances":
        return work_mac_shard(words)
    # Keep the two golden families in place. Spread the independent suites
    # that took runner 4 to 164 CPU seconds (PR 2056) across the other three.
    return {"tests/agent-scratch": "1", "tests/launchd-reload": "1", "tests/agent-docker": "1",
            "tests/t3-hub": "2", "tests/agent-browser": "2",
            "tests/profiles": "3", "tests/hub": "3", "tests/instances": "3", "tests/agent-events": "3"}.get(suite, "4")


def main():
    if sys.argv[1:2] == ["--work-mac-golden"]:
        for line in sys.stdin:
            test_class = json.loads(line)["test"].split(".")[-2]
            if work_mac_shard([test_class]) == sys.argv[2]:
                sys.stdout.write(line)
        return
    cmds = [line.strip() for line in sys.stdin if line.strip()]
    shard = os.environ.pop("MISE_TESTS_SHARD", "")
    if shard:
        cmds = [cmd for cmd in cmds if mac_shard(cmd) == shard]
        if not cmds:
            sys.exit(f"No macOS commands for shard {shard}")
    jobs = int(os.environ.get("MISE_TESTS_JOBS") or os.cpu_count() or 2)
    t0 = time.time()
    rows = []
    with cf.ThreadPoolExecutor(jobs) as ex:
        futs = [ex.submit(run, c) for c in cmds]
        for f in cf.as_completed(futs):
            cmd, rc, secs, out, cpu = f.result()
            print("::group::%s (exit %d, %.0f s, cpu %s s)" % (cmd, rc, secs, "?" if cpu is None else "%.0f" % cpu))
            print(out, end="" if out.endswith("\n") else "\n")
            print("::endgroup::", flush=True)
            rows.append((secs, rc, cmd, cpu))
    total = sum(r[3] or 0 for r in rows)
    print("--- %d commands, %d at a time, %.0f s wall, %.0f cpu-s" % (len(cmds), jobs, time.time() - t0, total))
    for secs, rc, cmd, cpu in sorted(rows, reverse=True):
        print("%6.0f s  cpu %5s  exit %d  %s" % (secs, "?" if cpu is None else "%.0f" % cpu, rc, cmd))
    sys.exit(1 if any(r[1] for r in rows) else 0)


if __name__ == "__main__":
    main()
