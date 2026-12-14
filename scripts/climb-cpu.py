#!/usr/bin/env python3
"""climb-cpu.py SUITE [--record FILE | --check FILE] [--runs N] [-- UNITTEST ARGS...]: score and guard one suite's CPU climb.

usage: scripts/climb-cpu.py tests/foo --record /tmp/foo.ids.json         once, before the climb: write the suite's ids and what each did
       scripts/climb-cpu.py tests/foo --check  /tmp/foo.ids.json         after each step: run it, compare, print the score
       scripts/climb-cpu.py tests/ci-par -k Class --check F -- -p 'test_x*.py'   extra `unittest discover` arguments go after `--`

It runs only this suite (`python3 scripts/unittest-ids.py discover -s SUITE -v [ARGS]`, so the ids come from the same recorder CI uses) N times (default 3).
Every run must exit 0 and produce the same ids with the same outcomes (ok / skipped) as the record: an id lost, added or changed from ok to skipped is a
failure, so a cut that deletes or weakens a test is never counted as a gain. The score is the median over the runs of the CPU seconds (user + system, the
suite's own children included, from wait4) that the run used. The last line printed is `score: <cpu-s>`; a hill-climb reads it and keeps a step that lowers it
beyond the spread (the line before it, `spread: <max-min>`).

A suite that cannot run here (tests/work-mac-instances is macOS only, tests/agent-browser's test_login_fill.py needs /usr/bin/google-chrome-stable) is
profiled from the hosted run (scripts/ci-run-record.py's units) and stays out of this climb. Profiling loops run on kgate, never on a dev machine.
Exit 0 clean, 1 a run failed or the ids/outcomes changed, 2 misuse.
"""
import argparse
import glob
import json
import os
import statistics
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)


def one_run(suite, extra, root=REPO):
    """(rc, cpu seconds, {id: outcome}, output) of one run of the suite through unittest-ids.py."""
    with tempfile.TemporaryDirectory() as ids_dir:
        env = dict(os.environ, CI_IDS_DIR=ids_dir)
        p = subprocess.Popen([sys.executable, os.path.join(HERE, "unittest-ids.py"), "discover", "-s", suite, "-v", *extra], cwd=root, env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
        out = p.stdout.read()
        _, status, ru = os.wait4(p.pid, 0)
        p.returncode = os.waitstatus_to_exitcode(status)   # reaped here: Popen must not wait a second time
        outcomes = {}
        for path in sorted(glob.glob(os.path.join(ids_dir, "*.json"))):
            with open(path) as f:
                side = json.load(f)
            for tid, outcome, _reason in side.get("ran", []):
                outcomes[f"{side.get('unit', '?')}::{tid}"] = outcome
        return p.returncode, ru.ru_utime + ru.ru_stime, outcomes, out


def compare(record, outcomes):
    """Problems: ids lost, ids added, outcomes changed (ok to anything else is a weakening)."""
    problems = [f"id lost: {i}" for i in sorted(set(record) - set(outcomes))]
    problems += [f"id added: {i}" for i in sorted(set(outcomes) - set(record))]
    problems += [f"outcome changed {record[i]} -> {outcomes[i]}: {i}" for i in sorted(set(record) & set(outcomes)) if record[i] != outcomes[i]]
    return problems


def main(argv):
    if "--" in argv:
        k = argv.index("--")
        argv, extra = argv[:k], argv[k + 1:]
    else:
        extra = []
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("suite")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--record")
    mode.add_argument("--check")
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--root", default=REPO, help="the folder SUITE is in and the suite runs from (default: this repo; a test passes a scratch folder)")
    ap.add_argument("-k", action="append", default=[], help="a `unittest -k` filter (repeatable)")
    args = ap.parse_args(argv)
    if args.runs < 1:
        ap.error("--runs must be at least 1")
    extra = [a for k in args.k for a in ("-k", k)] + extra
    if not os.path.isdir(os.path.join(args.root, args.suite)):
        print(f"climb-cpu: {args.suite} is not a folder of the repo", file=sys.stderr)
        return 2
    record = None
    if args.check:
        try:
            with open(args.check) as f:
                record = json.load(f)
        except (OSError, ValueError) as e:
            print(f"climb-cpu: cannot read the record {args.check}: {e}", file=sys.stderr)
            return 2
    cpus, first = [], None
    for n in range(args.runs):
        rc, cpu, outcomes, out = one_run(args.suite, extra, args.root)
        if rc != 0 or not outcomes:
            print(out[-3000:])
            print(f"CLIMB: run {n + 1} {'exited ' + str(rc) if rc else 'recorded no id'}: the suite must pass, and run, every time")
            return 1
        if first is None:
            first = outcomes
        elif outcomes != first:
            print("CLIMB: two runs of the same tree disagree: " + "; ".join(compare(first, outcomes)[:5]))
            return 1
        cpus.append(cpu)
    if args.record:
        with open(args.record, "w") as f:
            json.dump(first, f, sort_keys=True, indent=0)
        print(f"recorded {len(first)} ids ({sum(1 for v in first.values() if v == 'skipped')} skipped) in {args.record}")
    else:
        problems = compare(record, first)
        for p in problems:
            print(f"CLIMB: {p}")
        if problems:
            return 1
        print(f"ids and outcomes equal the record ({len(first)} ids)")
    print(f"runs (cpu-s): {', '.join(f'{c:.2f}' for c in cpus)}")
    print(f"spread: {max(cpus) - min(cpus):.2f}")
    print(f"score: {statistics.median(cpus):.2f}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
