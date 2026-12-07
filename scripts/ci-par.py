#!/usr/bin/env python3
"""Run the Linux unittest suites in parallel (CI).

usage: ci-par.py [--per-test DIR]... [--split N DIR]... [--shards N DIR [--hold ID]... [--hold-file FILE]] [SUITE[:PATTERN]]...

--per-test DIR   every test id that `unittest discover -s DIR` finds runs in its own process,
                 16 at a time, with DIR as the working directory. The processes are forked from one that has imported the test
                 modules (scripts/ci-par-fork.py), so each id has its own process and status without a new interpreter and imports.
--split N DIR[:PATTERN]  the test ids that `unittest discover -s DIR [-p PATTERN]` finds, dealt round-robin to N processes (so slow tests spread) that run at once,
                 with DIR as the working directory. Each process is forked from one that has imported the test modules (scripts/ci-par-fork.py)
                 and runs its ids one after another. For a suite whose tests mostly wait: its wall time falls to about its slowest part, and
                 a module's start-up is paid N times, not once per test. Repeatable. Each part reports as `DIR [part K of N]`.
--shards N DIR   the test ids that `unittest discover -s DIR` finds run in N processes (every Nth id to each, so slow tests spread),
                 with DIR as the working directory, in the suite pool. For a suite whose start-up is dear (a process per test
                 would pay it 600 times) and whose tests share nothing on disk. Its counts are summed under DIR. It prints the selection first, e.g.
                 `tests/kgate: 612 ids, 15 held, the other 597 dealt round-robin to 4 parts: 150, 149, 149, 149`.
--hold ID        with --shards: leave this test id out of the shards (a timing-bound test that fails under load). The caller runs
                 it, and an id that DIR does not hold is an error, so a stale name cannot drop a test unseen.
--hold-file FILE one test id a line, each held as --hold ID holds it (blank lines are skipped).
SUITE[:PATTERN]  `python3 -m unittest discover -s SUITE [-p PATTERN] -v`, one per CPU at a time, run from the current directory (the repo
                 root in CI). Each suite gets its own process, forked from one that has started Python and imported unittest
                 (scripts/ci-par-suites.py), so the interpreter start is paid once, not once per suite.

Both pools run at once. Prints the wall time and, for each failure, its name and its full output.
Exits 1 if anything fails, including a per-test directory whose tests cannot be listed or are empty.

Units and shards. The work the arguments name is a list of units (build_units): each plain suite, each --per-test DIR, each part of a --split suite and
each part of the --shards directory (`SPEC [part K of N]`). With CI_SHARD=K/N this run does only its share: the units are put longest first by their seconds in
CI_SHARD_DURATIONS (default scripts/ci-shard-durations.json, a JSON object of unit key -> seconds, the format kgate-split's durations file has; a unit it does not
name counts as the median) and shard K takes units[K-1::N], so N runs with K = 1..N do every unit once between them (scripts/check-shards.py proves it). CI_SHARD unset
runs every unit, as before. CI_SHARD_REPORT=FILE writes a JSON report of the run (the shard, the units dealt to it and run, their seconds, the wall time).
--units prints the unit list as JSON and exits, reading no hold file (what scripts/check-shards.py expects the shards to have run).
"""
import argparse
import concurrent.futures as cf
import glob
import json
import os
import re
import subprocess
import sys
import threading
import time

TEST_PROCESSES = 16


def read(path):
    with open(path) as f:
        return f.read()


def available_cpus(cgroup="/sys/fs/cgroup"):
    """CI_PAR_JOBS (a positive integer) wins. Otherwise the CPUs this process may use: the smallest of the cgroup CPU quota (rounded up), the affinity mask and os.cpu_count().
    In a pod os.cpu_count() is the node's CPUs, not the pod's limit, and a kgate pod has a CPU request but no limit, so set CI_PAR_JOBS there. No quota or no cgroup file: no cap from that source."""
    forced = os.environ.get("CI_PAR_JOBS", "")
    if forced.isdigit() and int(forced) > 0:
        return int(forced)
    n = os.cpu_count() or 1
    if hasattr(os, "sched_getaffinity"):
        n = min(n, len(os.sched_getaffinity(0)) or n)
    try:  # cgroup v2: "max 100000" or "<quota> <period>"
        quota, period = read(os.path.join(cgroup, "cpu.max")).split()[:2]
    except (OSError, ValueError):
        try:  # cgroup v1: -1 means no quota
            quota = read(os.path.join(cgroup, "cpu/cpu.cfs_quota_us")).strip()
            period = read(os.path.join(cgroup, "cpu/cpu.cfs_period_us")).strip()
        except OSError:
            return n
    if quota in ("max", "-1") or not quota.isdigit() or not period.isdigit() or int(period) == 0:
        return n
    return max(1, min(n, -(-int(quota) // int(period))))


# Suites are CPU-bound, so one per available CPU (4 on the GitHub runner, the pod's limit on kgate). Per-test heavy-gate stays at 16: those tests sleep.
SUITE_PROCESSES = available_cpus()
LIST_TESTS = """
import sys, unittest
pattern = sys.argv[1] if len(sys.argv) > 1 else "test*.py"
def ids(suite):
    for t in suite:
        if isinstance(t, unittest.TestSuite):
            yield from ids(t)
        else:
            yield t.id()
for tid in ids(unittest.TestLoader().discover('.', pattern=pattern)):
    print(tid)
"""


def list_tests(d, pattern="test*.py"):
    """The test ids `discover -s d -p pattern` finds, or raise with the listing's output."""
    r = subprocess.run([sys.executable, "-c", LIST_TESTS, pattern], cwd=d, capture_output=True, text=True)
    if r.returncode or not r.stdout.strip():
        raise RuntimeError(f"could not list tests in {d} (exit {r.returncode}):\n{r.stdout}{r.stderr}")
    return r.stdout.split()


HELD = []   # (job, seconds the output pipe stayed open after the job exited, holders): printed with the summary


def pipe_holders(inode):
    """Each other process that still has the pipe open, as "pid cmdline". Reads /proc only."""
    found = []
    for fd in glob.glob("/proc/[0-9]*/fd/*"):
        try:
            if os.readlink(fd) == f"pipe:[{inode}]":
                pid = fd.split("/")[2]
                if pid == str(os.getpid()):   # this runner, reading the pipe
                    continue
                with open(f"/proc/{pid}/cmdline", "rb") as f:
                    line = f.read().replace(bytes(1), b" ").decode(errors="replace").strip()
                found.append(f"{pid} {line[:160]}")
        except OSError:
            pass
    return sorted(set(found))


def run(cmd, cwd):
    """Run cmd and return (rc, output, secs). A job's output ends only when every process holding its pipe exits, so a test that
    leaves a background process behind holds the pass open with no CPU in use. When the pipe outlives the job by over 2 s, name the
    holders in HELD, so the stall is visible instead of silent."""
    start = time.monotonic()
    p = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    inode = os.fstat(p.stdout.fileno()).st_ino
    chunks = []
    reader = threading.Thread(target=lambda: chunks.append(p.stdout.read()), daemon=True)
    reader.start()
    p.wait()
    exited = time.monotonic()
    reader.join(2)
    if reader.is_alive():
        holders = pipe_holders(inode)
        reader.join()
        HELD.append((" ".join(cmd[1:3])[:120], time.monotonic() - exited, holders))
    p.stdout.close()
    return p.returncode, b"".join(chunks).decode(errors="replace"), time.monotonic() - start


def counts(output):
    """(tests run, tests skipped) from the LAST `Ran N tests` line and the result line after it: unittest's own summary of
    this process. Earlier lines can be a test's echo of a child run, which must not count."""
    ran = re.findall(r"^Ran (\d+) tests?", output, re.M)
    if not ran:
        return 0, 0
    tail = output[output.rindex("\nRan " if "\nRan " in output else "Ran "):]
    skipped = re.search(r"^(?:OK|FAILED) \(.*?skipped=(\d+)", tail, re.M)
    return int(ran[-1]), int(skipped.group(1)) if skipped else 0


DURATIONS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ci-shard-durations.json")


def build_units(args):
    """The units of work `args` (the parsed command line) names, as dicts {"key", "kind", "parent", "spec", "part", "parts"}, in the order the run starts them.
    kind: "per-test" (the directory, one unit), "split" (part K of --split N), "shards" (part K of --shards N), "suite" (a plain SUITE[:PATTERN]).
    key is the name the unit's result carries: `SPEC [part K of N]` for a part, else the argument. parent is the argument the unit belongs to (a suite's
    count is by parent). Nothing is listed or opened here: a split or shard part that finds no test is the run's failure, not this list's."""
    units = []
    for d in args.per_test:
        units.append({"key": d, "kind": "per-test", "parent": d, "spec": d, "part": 0, "parts": 0})
    for n, spec in args.split:
        units += [{"key": f"{spec} [part {k} of {n}]", "kind": "split", "parent": spec, "spec": spec, "part": k, "parts": int(n)} for k in range(1, int(n) + 1)]
    if args.shards:
        n, d = args.shards
        units += [{"key": f"{d} [part {k} of {n}]", "kind": "shards", "parent": d, "spec": d, "part": k, "parts": int(n)} for k in range(1, int(n) + 1)]
    units += [{"key": s, "kind": "suite", "parent": s, "spec": s, "part": 0, "parts": 0} for s in args.suites]
    return units


def parse_shard(text):
    """(K, N) from CI_SHARD=K/N with 1 <= K <= N, or raise ValueError."""
    k, _, n = text.partition("/")
    if not (k.isdigit() and n.isdigit() and 1 <= int(k) <= int(n)):
        raise ValueError(f"CI_SHARD must be K/N with 1 <= K <= N, not {text!r}")
    return int(k), int(n)


def load_durations(path):
    """{unit key: seconds} from the JSON object in `path`; {} when there is no such file. A file that is not that object raises ValueError."""
    try:
        raw = json.loads(read(path))
    except FileNotFoundError:
        return {}
    except ValueError as e:
        raise ValueError(f"durations file {path}: {e}")
    if not isinstance(raw, dict) or any(isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0 for v in raw.values()):
        raise ValueError(f"durations file {path} must be a JSON object of unit key -> seconds (a number of 0 or more)")
    return raw


def deal(units, durations, k, n):
    """Shard k of n (1-based): the units longest first by `durations` (a key it lacks counts as the median of those it has, 1 s with none), then every nth from the kth.
    Python's sort is stable, so equal units keep their order in `units`, and the same inputs always give the same shares."""
    known = sorted(durations[u["key"]] for u in units if u["key"] in durations)
    median = known[len(known) // 2] if known else 1.0
    ordered = sorted(units, key=lambda u: -durations.get(u["key"], median))
    return ordered[k - 1::n]


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--per-test", action="append", default=[], metavar="DIR")
    ap.add_argument("--split", nargs=2, action="append", default=[], metavar=("N", "DIR"))
    ap.add_argument("--shards", nargs=2, metavar=("N", "DIR"))
    ap.add_argument("--hold", action="append", default=[], metavar="ID")
    ap.add_argument("--hold-file", metavar="FILE")
    ap.add_argument("--units", action="store_true", help="print the unit list as JSON and exit")
    ap.add_argument("suites", nargs="*", metavar="SUITE[:PATTERN]")
    args = ap.parse_args()
    if args.hold_file and not args.units:   # opened here, at parse time; --units lists units and needs none of the held ids
        try:
            args.hold += [line.strip() for line in open(args.hold_file) if line.strip()]
        except OSError as e:
            ap.error(f"--hold-file: {e}")
    if (args.hold or args.hold_file) and not args.shards:
        ap.error("--hold and --hold-file need --shards")
    if any(not (n.isdigit() and int(n) > 0) for n, _ in args.split):
        ap.error("--split N must be a positive integer")
    if args.shards and not (args.shards[0].isdigit() and int(args.shards[0]) > 0):
        ap.error("--shards N must be a positive integer")

    units = build_units(args)
    if args.units:
        json.dump({"units": units}, sys.stdout)
        print()
        return 0
    shard = None
    # Read the shard settings once and take them out of the environment: the suites this run starts inherit it, and a test that runs ci-par itself must not deal
    # or write the report of THIS run.
    settings = {name: os.environ.pop(name, "") for name in ("CI_SHARD", "CI_SHARD_REPORT", "CI_SHARD_DURATIONS", "CI_SHARD_EXTRAS", "CI_SHARD_OUT")}
    if settings["CI_SHARD"]:
        try:
            shard = parse_shard(settings["CI_SHARD"])
            units = deal(units, load_durations(settings["CI_SHARD_DURATIONS"] or DURATIONS_FILE), *shard)
        except ValueError as e:
            ap.error(str(e))
        print(f"ci-par: shard {shard[0]}/{shard[1]}: {len(units)} units dealt: " + ", ".join(u["key"] for u in units[:6]) + (", ..." if len(units) > 6 else ""), flush=True)
    suite_specs = [u["spec"] for u in units if u["kind"] == "suite"]

    failures = []   # (name, secs, output) for work that never started
    test_count = 0
    start = time.monotonic()
    results = []   # (name, rc, output, secs)
    with cf.ThreadPoolExecutor(TEST_PROCESSES) as tests_pool, cf.ThreadPoolExecutor(SUITE_PROCESSES) as suite_pool, cf.ThreadPoolExecutor(1) as suites_pool:
        pending = {}
        unit_secs = {}   # unit key -> seconds, for a per-test directory (its parts and suites have a result of their own)
        per_test_dirs = {u["spec"] for u in units if u["kind"] == "per-test"}

        def submit(name, cmd, cwd, kind, group):
            pool = tests_pool if kind == "fork" else suites_pool if kind == "suites" else suite_pool
            fut = pool.submit(run, cmd, cwd or os.getcwd())
            pending[fut] = (name, group, kind)
            return fut

        if suite_specs:   # one process forks each suite from an interpreter that has imported unittest (scripts/ci-par-suites.py), SUITE_PROCESSES at a time
            # started first: it needs no listing, so it runs while the directories below are listed
            submit("the suite pool", [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "ci-par-suites.py"), str(SUITE_PROCESSES), *suite_specs],
                   None, "suites", None)
        # Each directory's jobs are forked from one process that finds the ids itself (scripts/ci-par-fork.py), so a directory's test modules are imported
        # once, not once to list the ids and again to run them. The jobs start in the order given, so the slow ones still go first.
        fork_py = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ci-par-fork.py")

        def submit_fork(d, pattern, parts, jobs, name, group, only=None):
            """`only`: the 1-based parts of `parts` this run does (a shard's share of a split suite); None is all of them, named as they always were."""
            cmd = [sys.executable, fork_py, d, pattern, str(parts), str(jobs), name] + ([",".join(map(str, only))] if only else [])
            forks[submit(name, cmd, None, "fork", group)] = d

        forks = {}   # a fork job's future -> its directory
        for u in units:
            if u["kind"] == "per-test":
                submit_fork(u["spec"], "test*.py", 0, TEST_PROCESSES, u["spec"], u["spec"])
        done_splits = set()
        for u in units:
            if u["kind"] == "split" and (u["spec"], u["parts"]) not in done_splits:
                done_splits.add((u["spec"], u["parts"]))
                mine = [v["part"] for v in units if v["kind"] == "split" and (v["spec"], v["parts"]) == (u["spec"], u["parts"])]
                d, _, pattern = u["spec"].partition(":")
                submit_fork(d, pattern or "test*.py", u["parts"], len(mine), u["spec"], u["spec"], None if len(mine) == u["parts"] else sorted(mine))
        mine_shards = sorted(u["part"] for u in units if u["kind"] == "shards")
        if mine_shards:
            n, d = int(args.shards[0]), args.shards[1]
            try:
                ids = list_tests(d)   # the shards are separate `python3 -m unittest` processes (kgate's tests fail forked from one that imported them all), so this listing is theirs alone
                if [h for h in args.hold if h not in ids]:
                    raise RuntimeError(f"--hold names tests that {d} does not hold: {[h for h in args.hold if h not in ids]}")
            except RuntimeError as e:
                failures.append((d, 0.0, str(e)))
            else:
                listed = len(ids)
                ids = [i for i in ids if i not in args.hold]
                print(f"{d}: {listed} ids, {len(args.hold)} held, the other {len(ids)} dealt round-robin to {n} parts: "
                      + ", ".join(str(len(ids[k::n])) for k in range(n)), flush=True)
                for k in range(n):
                    if k + 1 not in mine_shards:
                        continue
                    part = ids[k::n]
                    if part:   # no ids would make unittest discover everything in DIR
                        submit(f"{d} [part {k + 1} of {n}]", [sys.executable, "-m", "unittest", "-v", *part], d, "suite", d)
        for fut in cf.as_completed(pending):
            rc, out, secs = fut.result()
            name, group, kind = pending[fut]
            if kind == "suites":   # the suite runner's answer: one record per suite
                try:
                    results += [(r["suite"], r["rc"], r["out"], r["secs"], r["suite"]) for r in json.loads(out)]
                except ValueError:
                    failures += [(spec, secs, f"the suite runner gave no result (exit {rc}):\n{out}") for spec in suite_specs]   # a FAIL line per suite, as the gate reads them
            elif kind == "fork":   # the fork runner's answer: what it found and one record per id (or per part)
                d = forks[fut]
                if group in per_test_dirs:
                    unit_secs[group] = secs
                try:
                    answer = json.loads(out)
                except ValueError:
                    failures.append((name, secs, f"the per-test runner gave no result (exit {rc}):\n{out}"))
                    continue
                if "error" in answer:
                    failures.append((d, 0.0, answer["error"]))
                    continue
                test_count += answer["listed"]
                results += [(r["name"], r["rc"], r["out"], r["secs"], group) for r in answer["results"]]
            else:
                results.append((name, rc, out, secs, group))
    wall = time.monotonic() - start

    for name, secs, output in failures:
        print(f"FAIL {name} ({secs:.1f}s)\n{output}")
    for name, rc, output, secs, _ in results:
        if rc:
            print(f"FAIL {name} (exit {rc}, {secs:.1f}s)\n{output}")
    # Per-suite counts, so a run on another machine can be compared with this one: a pass that skips tests is not the same check.
    # Per-test ids are summed under their suite directory.
    totals = {}
    for _, _, output, _, group in results:
        r, k = counts(output)
        t = totals.setdefault(group, [0, 0])
        t[0] += r
        t[1] += k
    print("suite counts (ran, skipped):")
    for key in sorted(totals):
        print(f"  {key}: {totals[key][0]} ran, {totals[key][1]} skipped")
    failed = len(failures) + sum(1 for _, rc, _, _, _ in results if rc)
    serial = sum(r[3] for r in results)
    slowest = sorted(results, key=lambda r: r[3], reverse=True)[:3]
    print(f"ci-par: {len(suite_specs)} suites ({SUITE_PROCESSES} at a time), {test_count} per-test ids ({TEST_PROCESSES} at a time), "
          f"wall {wall:.1f}s, serial sum {serial:.0f}s, {failed} failed")
    for job, secs, holders in HELD:
        print(f"HELD {job}: its output pipe stayed open {secs:.1f}s after it exited, held by: " + ("; ".join(holders) or "none found"))
    print("slowest: " + ", ".join(f"{name} {secs:.0f}s" for name, _, _, secs, _ in slowest))
    if settings["CI_SHARD_REPORT"]:
        keys = {u["key"] for u in units}
        secs_of = dict(unit_secs)
        for name, _, _, secs, group in results:
            key = name if name in keys else group if group in keys else None
            if key and key not in unit_secs:
                secs_of[key] = round(secs_of.get(key, 0) + secs, 2) if key == group != name else round(secs, 2)
        with open(settings["CI_SHARD_REPORT"], "w") as f:
            json.dump({"shard": f"{shard[0]}/{shard[1]}" if shard else None, "assigned": [u["key"] for u in units],
                       "ran": sorted({name for name, _, _, _, _ in results if name in keys} | {group for _, _, _, _, group in results if group in keys} | set(unit_secs)),
                       "secs": {k: round(v, 2) for k, v in secs_of.items()}, "suites": len(suite_specs), "wall": round(wall, 1), "failed": failed,
                       "extras": settings["CI_SHARD_EXTRAS"] == "1"}, f, indent=1)
    sys.stdout.flush()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
