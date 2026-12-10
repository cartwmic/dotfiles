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

Environment CI_PAR_HOLD_UNTIL=SPEC=DONEFILE:LOGFILE holds the suite SPEC out of the suite pool until DONEFILE exists (scripts/ci-par-suites.py says how).

Both pools run at once. Prints the wall time and, for each failure, its name and its full output.
Exits 1 if anything fails, including a per-test directory whose tests cannot be listed or are empty.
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

_here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _here)
import ci_pyfork  # noqa: E402  (which folders run through pyfork)
sys.path.remove(_here)   # the one just inserted: sys.path is left as it was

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


def run(cmd, cwd, env=None):
    """Run cmd and return (rc, output, secs, cpu). cpu is the job's user+system CPU seconds with the children it waited for, read from the
    rusage of its own wait4 (not getrusage(RUSAGE_CHILDREN), which is process-wide and run() runs on many threads). A job's output ends only when every process holding its pipe exits, so a test that
    leaves a background process behind holds the pass open with no CPU in use. When the pipe outlives the job by over 2 s, name the
    holders in HELD, so the stall is visible instead of silent."""
    start = time.monotonic()
    p = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    inode = os.fstat(p.stdout.fileno()).st_ino
    chunks = []
    reader = threading.Thread(target=lambda: chunks.append(p.stdout.read()), daemon=True)
    reader.start()
    _, status, ru = os.wait4(p.pid, 0)
    p.returncode = os.waitstatus_to_exitcode(status)   # Popen must not reap a second time
    cpu = ru.ru_utime + ru.ru_stime
    exited = time.monotonic()
    reader.join(2)
    if reader.is_alive():
        holders = pipe_holders(inode)
        reader.join()
        HELD.append((" ".join(cmd[1:3])[:120], time.monotonic() - exited, holders))
    p.stdout.close()
    return p.returncode, b"".join(chunks).decode(errors="replace"), time.monotonic() - start, cpu


def busy_cpu_seconds(cgroup="/sys/fs/cgroup", own="/proc/self/cgroup", stat="/proc/stat"):
    """CPU seconds the machine has been busy so far: this cgroup's cpu.stat usage_usec when readable (as ci-par-suites.py's Admission reads
    it), else the busy jiffies (every field of /proc/stat's cpu line except idle and iowait) at 100 per second. None when neither can be read."""
    try:
        with open(own) as f:
            rel = next(line.strip().split(":", 2)[2] for line in f if line.startswith("0::"))
        with open(os.path.join(cgroup, rel.lstrip("/"), "cpu.stat")) as f:
            return int(next(line.split()[1] for line in f if line.startswith("usage_usec "))) / 1e6
    except (OSError, StopIteration, ValueError, IndexError):
        pass
    try:
        with open(stat) as f:
            fields = [int(x) for x in f.readline().split()[1:]]
        return (sum(fields[:8]) - fields[3] - fields[4]) / os.sysconf("SC_CLK_TCK")   # user nice system idle iowait irq softirq steal
    except (OSError, ValueError, IndexError):
        return None


def unit_cpu_report(units, busy, cpus, wall):
    """The `unit-cpu` section: the units (name, group, wall secs, cpu secs) by CPU, then the sum, the machine's busy CPU seconds, the share of
    that busy time the units account for (below 90 percent, per-unit CPU is not a ranking: daemonised and re-parented processes are missed)
    and the utilisation (busy / (cpus x wall)). Returns (text, record). No line starts with `FAIL ` or `Ran `: ci-main-status and counts() read those."""
    total = sum(u[3] for u in units)
    lines = ["unit-cpu (cpu s, wall s, cpu/wall, unit): by CPU, from each unit's own wait4"]
    for name, _, secs, cpu in sorted(units, key=lambda u: u[3], reverse=True):
        lines.append(f"  {cpu:7.1f} {secs:7.1f} {cpu / secs if secs else 0:5.2f}  {name}")
    coverage = total / busy if busy else None
    util = busy / (cpus * wall) if busy is not None and wall else None
    lines.append(f"unit-cpu total: {total:.0f} cpu-s over {len(units)} units; machine busy "
                 + ("unknown" if busy is None else f"{busy:.0f} cpu-s") + f"; coverage "
                 + ("unknown" if coverage is None else f"{coverage:.0%}") + f"; utilisation "
                 + ("unknown" if util is None else f"{util:.0%}") + f" of {cpus} cpus x {wall:.0f}s")
    record = {"sigma_unit_cpu": round(total, 2), "busy_cpu": None if busy is None else round(busy, 2), "coverage": None if coverage is None else round(coverage, 3),
              "utilisation": None if util is None else round(util, 3), "cpus": cpus, "wall": round(wall, 2),
              "units": [{"name": n, "group": g, "wall": round(s, 2), "cpu": round(c, 2)} for n, g, s, c in units]}
    return "\n".join(lines), record


def counts(output):
    """(tests run, tests skipped) from the LAST `Ran N tests` line and the result line after it: unittest's own summary of
    this process. Earlier lines can be a test's echo of a child run, which must not count."""
    ran = re.findall(r"^Ran (\d+) tests?", output, re.M)
    if not ran:
        return 0, 0
    tail = output[output.rindex("\nRan " if "\nRan " in output else "Ran "):]
    skipped = re.search(r"^(?:OK|FAILED) \(.*?skipped=(\d+)", tail, re.M)
    return int(ran[-1]), int(skipped.group(1)) if skipped else 0


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--per-test", action="append", default=[], metavar="DIR")
    ap.add_argument("--split", nargs=2, action="append", default=[], metavar=("N", "DIR"))
    ap.add_argument("--shards", nargs=2, metavar=("N", "DIR"))
    ap.add_argument("--hold", action="append", default=[], metavar="ID")
    ap.add_argument("--hold-file", metavar="FILE")
    ap.add_argument("suites", nargs="*", metavar="SUITE[:PATTERN]")
    args = ap.parse_args()
    if args.hold_file:
        try:
            args.hold += [line.strip() for line in open(args.hold_file) if line.strip()]
        except OSError as e:
            ap.error(f"--hold-file: {e}")
    if args.hold and not args.shards:
        ap.error("--hold and --hold-file need --shards")
    if any(not (n.isdigit() and int(n) > 0) for n, _ in args.split):
        ap.error("--split N must be a positive integer")
    if args.shards and not (args.shards[0].isdigit() and int(args.shards[0]) > 0):
        ap.error("--shards N must be a positive integer")

    # CI_PAR_HOLD_UNTIL=SPEC=DONEFILE:LOGFILE (see scripts/ci-par-suites.py) is for the suite pool only: it is taken out of this process's environment, so no other job
    # (a forked part, a kgate shard) and no test it starts inherits it, and given to the pool's process alone.
    hold_until = os.environ.pop("CI_PAR_HOLD_UNTIL", "")
    suites_env = dict(os.environ, CI_PAR_HOLD_UNTIL=hold_until) if hold_until else None
    failures = []   # (name, secs, output) for work that never started
    test_count = 0
    start = time.monotonic()
    busy0 = busy_cpu_seconds()
    results = []   # (name, rc, output, secs, group, cpu)
    with cf.ThreadPoolExecutor(TEST_PROCESSES) as tests_pool, cf.ThreadPoolExecutor(SUITE_PROCESSES) as suite_pool, cf.ThreadPoolExecutor(1) as suites_pool:
        pending = {}

        def submit(name, cmd, cwd, kind, group, env=None):
            pool = tests_pool if kind == "fork" else suites_pool if kind == "suites" else suite_pool
            fut = pool.submit(run, cmd, cwd or os.getcwd(), env)
            pending[fut] = (name, group, kind)
            return fut

        if args.suites:   # one process forks each suite from an interpreter that has imported unittest (scripts/ci-par-suites.py), SUITE_PROCESSES at a time
            # started first: it needs no listing, so it runs while the directories below are listed
            submit("the suite pool", [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "ci-par-suites.py"), str(SUITE_PROCESSES), *args.suites],
                   None, "suites", None, env=suites_env)
        # Each directory's jobs are forked from one process that finds the ids itself (scripts/ci-par-fork.py), so a directory's test modules are imported
        # once, not once to list the ids and again to run them. The jobs start in the order given, so the slow ones still go first.
        fork_py = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ci-par-fork.py")

        def submit_fork(d, pattern, parts, jobs, name, group):
            forks[submit(name, [sys.executable, fork_py, d, pattern, str(parts), str(jobs), name], None, "fork", group)] = d

        forks = {}   # a fork job's future -> its directory
        for d in args.per_test:
            submit_fork(d, "test*.py", 0, TEST_PROCESSES, d, d)
        for n, spec in args.split:
            d, _, pattern = spec.partition(":")
            submit_fork(d, pattern or "test*.py", int(n), int(n), spec, spec)
        if args.shards:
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
                    part = ids[k::n]
                    if part:   # no ids would make unittest discover everything in DIR
                        exe, shard_env = ci_pyfork.child(d, os.environ)   # pyfork's shim unless scripts/ci-pyfork-real.txt lists d
                        submit(f"{d} [part {k + 1} of {n}]", [exe, os.path.join(os.path.dirname(os.path.abspath(__file__)), "unittest-ids.py"), "-v", *part], d, "suite", d, env=shard_env)
        for fut in cf.as_completed(pending):
            rc, out, secs, pool_cpu = fut.result()
            name, group, kind = pending[fut]
            if kind == "suites":   # the suite runner's answer: one record per suite
                try:
                    results += [(r["suite"], r["rc"], r["out"], r["secs"], r["suite"], r.get("cpu", 0.0)) for r in json.loads(out)]
                except ValueError:
                    failures += [(spec, secs, f"the suite runner gave no result (exit {rc}):\n{out}") for spec in args.suites]   # a FAIL line per suite, as the gate reads them
            elif kind == "fork":   # the fork runner's answer: what it found and one record per id (or per part)
                d = forks[fut]
                try:
                    answer = json.loads(out)
                except ValueError:
                    failures.append((name, secs, f"the per-test runner gave no result (exit {rc}):\n{out}"))
                    continue
                if "error" in answer:
                    failures.append((d, 0.0, answer["error"]))
                    continue
                test_count += answer["listed"]
                results += [(r["name"], r["rc"], r["out"], r["secs"], group, r.get("cpu", 0.0)) for r in answer["results"]]
            else:
                results.append((name, rc, out, secs, group, pool_cpu))
    wall = time.monotonic() - start
    busy1 = busy_cpu_seconds()

    for name, secs, output in failures:
        print(f"FAIL {name} ({secs:.1f}s)\n{output}")
    for name, rc, output, secs, _, _ in results:
        if rc:
            print(f"FAIL {name} (exit {rc}, {secs:.1f}s)\n{output}")
    # Per-suite counts, so a run on another machine can be compared with this one: a pass that skips tests is not the same check.
    # Per-test ids are summed under their suite directory.
    totals = {}
    for _, _, output, _, group, _ in results:
        r, k = counts(output)
        t = totals.setdefault(group, [0, 0])
        t[0] += r
        t[1] += k
    print("suite counts (ran, skipped):")
    for key in sorted(totals):
        print(f"  {key}: {totals[key][0]} ran, {totals[key][1]} skipped")
    failed = len(failures) + sum(1 for _, rc, _, _, _, _ in results if rc)
    serial = sum(r[3] for r in results)
    slowest = sorted(results, key=lambda r: r[3], reverse=True)[:3]
    print(f"ci-par: {len(args.suites)} suites ({SUITE_PROCESSES} at a time), {test_count} per-test ids ({TEST_PROCESSES} at a time), "
          f"wall {wall:.1f}s, serial sum {serial:.0f}s, {failed} failed")
    for job, secs, holders in HELD:
        print(f"HELD {job}: its output pipe stayed open {secs:.1f}s after it exited, held by: " + ("; ".join(holders) or "none found"))
    # CPU at the leaf level only: one entry per suite, per forked id or part, per kgate part. The pool wrappers' own rusage already holds
    # every child they waited for, so it is left out of the sum (the wrapper entry would count each of those CPU-s twice).
    units = [(name, group, secs, cpu) for name, _, _, secs, group, cpu in results]
    busy = busy1 - busy0 if busy0 is not None and busy1 is not None else None
    text, record = unit_cpu_report(units, busy, SUITE_PROCESSES, wall)
    print(text)
    out_json = os.environ.get("CI_PAR_UNIT_CPU_JSON")
    if out_json:
        with open(out_json, "w") as f:
            json.dump(record, f)
    print("slowest: " + ", ".join(f"{name} {secs:.0f}s" for name, _, _, secs, _, _ in slowest))
    sys.stdout.flush()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
