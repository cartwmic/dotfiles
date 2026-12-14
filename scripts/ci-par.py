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
A SUITE with a MEASURED_SECONDS entry (tests/t3-workflows) runs as one job per test*.py file, `SUITE:FILE`, heaviest first, in that same
suite pool: its files share the pool's CPUs, and no second pool starts. Its counts are summed under the directory, and it prints its elapsed
time from its first file to its last. A file its listing finds and no job runs, a spec named twice, or a file that runs a different number of
tests from its listing (less those a class or module setUp skipped) fails the run.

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


# Seconds each file of a measured suite takes alone, on a 4-CPU pod. They order its files, heaviest first, so the longest start earliest. They order
# the jobs and nothing else: a file not listed still runs, at the mean of the listed ones, and a listed file that is gone is ignored.
MEASURED_SECONDS = {
    "tests/t3-workflows": {
        "test_ask_owner.py": 23.345,
        "test_bars.py": 2.641,
        "test_coordinator_clear.py": 10.909,
        "test_decision.py": 23.389,
        "test_decision_cli.py": 26.62,
        "test_decision_measures.py": 0.82,
        "test_finding_triage.py": 75.389,
        "test_gate_park.py": 6.461,
        "test_gate_tracking.py": 0.212,
        "test_merge_gate_kit_run.py": 12.45,
        "test_merge_gate_public_patch.py": 54.926,
        "test_merge_gate_triage.py": 3.569,
        "test_node_worker.py": 1.196,
        "test_open_items.py": 33.166,
        "test_plane_lifecycle.py": 16.357,
        "test_review_acceptance.py": 12.239,
        "test_roster_round_check.py": 0.86,
        "test_schedule_approval.py": 1.162,
        "test_t3_workflows.py": 188.577,
        "test_t3_workflows_gate_and_watchdog.py": 206.923,
        "test_t3_workflows_stewards.py": 19.116,
        "test_vouch_workflow.py": 189.311,
        "test_watchdog_open_items.py": 0.0,
    },
}


def module_specs(d):
    """`d:FILE` for each test*.py in d, heaviest first by MEASURED_SECONDS, ties by name. A file it does not list counts as the mean of those it lists."""
    seconds = MEASURED_SECONDS[d]
    mean = sum(seconds.values()) / len(seconds)
    names = [os.path.basename(p) for p in glob.glob(os.path.join(d, "test*.py"))]
    return [f"{d}:{n}" for n in sorted(names, key=lambda n: (-seconds.get(n, mean), n))]


def module_ids(d):
    """{FILE: [test ids]} from the ids `discover -s d` lists, by the file the id's first part names. An id from a subpackage names no such file, so it is reported as not run."""
    files = {}
    for tid in list_tests(d):
        files.setdefault(tid.split(".")[0] + ".py", []).append(tid)
    return files


SETUP_SKIP = re.compile(r"(setUpClass|setUpModule) \(([\w.]+)\)[^\n]*\bskipped\b")   # unittest's line for a class or module setUp that skipped


def setup_skipped(ids, output):
    """How many of the listed ids a class or module setUp skipped. unittest reports that skip once and runs none of the tests under it, so `Ran` leaves them out."""
    names = {m.group(2) for m in SETUP_SKIP.finditer(output)}
    return sum(1 for tid in ids if tid.rsplit(".", 1)[0] in names or tid.split(".")[0] in names)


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

    n_suites = len(args.suites)   # the suites named on the command line: a measured suite counts once, however many files it runs
    measured = {}   # a measured suite's directory -> its SUITE:FILE specs, heaviest first
    expanded = []
    for spec in args.suites:
        if spec in MEASURED_SECONDS:
            measured[spec] = module_specs(spec)
            expanded += measured[spec]
        else:
            expanded.append(spec)
    args.suites = expanded
    group_of = {m: d for d, specs in measured.items() for m in specs}   # each file's spec -> its suite directory
    expect = {}   # a measured suite's directory -> {FILE: tests its listing finds}
    spans = {}   # a measured suite's directory -> (first file's start, last file's end), time.monotonic()
    failures = []   # (name, secs, output) for work that never started
    test_count = 0
    start = time.monotonic()
    results = []   # (name, rc, output, secs)
    with cf.ThreadPoolExecutor(TEST_PROCESSES) as tests_pool, cf.ThreadPoolExecutor(SUITE_PROCESSES) as suite_pool, cf.ThreadPoolExecutor(1) as suites_pool:
        pending = {}

        def submit(name, cmd, cwd, kind, group):
            pool = tests_pool if kind == "fork" else suites_pool if kind == "suites" else suite_pool
            fut = pool.submit(run, cmd, cwd or os.getcwd())
            pending[fut] = (name, group, kind)
            return fut

        if args.suites:   # one process forks each suite from an interpreter that has imported unittest (scripts/ci-par-suites.py), SUITE_PROCESSES at a time
            # started first: it needs no listing, so it runs while the directories below are listed
            submit("the suite pool", [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "ci-par-suites.py"), str(SUITE_PROCESSES), *args.suites],
                   None, "suites", None)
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
                        submit(f"{d} [part {k + 1} of {n}]", [sys.executable, "-m", "unittest", "-v", *part], d, "suite", d)
        for d in measured:   # the listing each file's count is checked against: made after every job has started, so it delays none of them
            try:
                expect[d] = module_ids(d)
            except RuntimeError as e:
                failures.append((d, 0.0, str(e)))
        for fut in cf.as_completed(pending):
            rc, out, secs = fut.result()
            name, group, kind = pending[fut]
            if kind == "suites":   # the suite runner's answer: one record per suite (a measured suite's files group under its directory)
                try:
                    records = json.loads(out)
                except ValueError:
                    failures += [(spec, secs, f"the suite runner gave no result (exit {rc}):\n{out}") for spec in args.suites]   # a FAIL line per suite, as the gate reads them
                else:
                    results += [(r["suite"], r["rc"], r["out"], r["secs"], group_of.get(r["suite"], r["suite"])) for r in records]
                    for r in records:
                        d = group_of.get(r["suite"])
                        if d:
                            lo, hi = spans.get(d, (r["start"], r["end"]))
                            spans[d] = (min(lo, r["start"]), max(hi, r["end"]))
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
                results += [(r["name"], r["rc"], r["out"], r["secs"], group) for r in answer["results"]]
            else:
                results.append((name, rc, out, secs, group))
    wall = time.monotonic() - start
    # A measured suite must add up to its listing: each file the listing has gets a job, each job's spec gives exactly one record, and each
    # record runs the tests the listing finds in its file, less those a class or module setUp skipped.
    for d, specs in measured.items():
        if d in expect:
            run_files = {spec.split(":", 1)[1] for spec in specs}
            for f in sorted(set(expect[d]) - run_files):
                failures.append((f"{d}:{f}", 0.0, f"not run: the listing finds {len(expect[d][f])} tests in {f}, and no job runs that file"))
    seen = {}
    for name, _, _, _, _ in results:
        seen[name] = seen.get(name, 0) + 1
    for spec in group_of:
        if seen.get(spec, 0) != 1:   # a spec named twice on the command line runs twice; a job that gave no record ran zero times
            failures.append((spec, 0.0, f"ran {seen.get(spec, 0)} times, expected once"))
    for name, _, output, secs, group in results:
        if name in group_of and group in expect:
            f = name.split(":", 1)[1]
            ids = expect[group].get(f, [])
            skipped = setup_skipped(ids, output)
            want, ran = len(ids) - skipped, counts(output)[0]
            if ran != want:
                failures.append((name, secs, f"incomplete: ran {ran} tests, expected {want} in {f} (the listing finds {len(ids)}, {skipped} under a setUp that skipped)"))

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
    for d in measured:   # the measured suite's own time, whatever its place in the pool: its first file's start to its last file's end
        if d in spans:
            ran, skipped = totals[d]
            print(f"{d}: elapsed {spans[d][1] - spans[d][0]:.1f}s from its first file to its last ({len(measured[d])} files, heaviest first, in the suite pool); "
                  f"tests {ran}, skips {skipped}")
    failed = len(failures) + sum(1 for _, rc, _, _, _ in results if rc)
    serial = sum(r[3] for r in results)
    slowest = sorted(results, key=lambda r: r[3], reverse=True)[:3]
    print(f"ci-par: {n_suites} suites ({SUITE_PROCESSES} at a time), {test_count} per-test ids ({TEST_PROCESSES} at a time), "
          f"wall {wall:.1f}s, serial sum {serial:.0f}s, {failed} failed")
    for job, secs, holders in HELD:
        print(f"HELD {job}: its output pipe stayed open {secs:.1f}s after it exited, held by: " + ("; ".join(holders) or "none found"))
    print("slowest: " + ", ".join(f"{name} {secs:.0f}s" for name, _, _, secs, _ in slowest))
    sys.stdout.flush()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
