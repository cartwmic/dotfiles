#!/usr/bin/env python3
"""Run the Linux unittest suites in parallel (CI).

usage: ci-par.py [--per-test DIR]... [--split N DIR]... [--shards N DIR [--hold ID]... [--hold-file FILE]] [SUITE[:PATTERN]]...
       ci-par.py --change-path tests/t3-workflows
       ci-par.py --change-shard 1/2|2/2 tests/t3-workflows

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
--change-path DIR  run every test in the workflow suite alone.
--change-shard 1/2|2/2 tests/t3-workflows  one half of the workflow suite for a two-pod change check; one half alone never passes the suite.
SUITE[:PATTERN]  `python3 -m unittest discover -s SUITE [-p PATTERN] -v`, one per CPU at a time, run from the current directory (the repo
                 root in CI). Each suite gets its own process, forked from one that has started Python and imported unittest
                 (scripts/ci-par-suites.py), so the interpreter start is paid once, not once per suite.
A SUITE with a MEASURED_SECONDS entry (tests/t3-workflows) runs as one job per test*.py file, `SUITE:FILE` (a CLASS_SPLIT file: one job per group of its classes, `SUITE:FILE#A+B`; LAND_FILE: LAND_GROUPS round-robin parts for Land and one job per other class), heaviest first, in that same
suite pool: its files share the pool's CPUs, and no second pool starts. A SUITE in POOLED_SHARDS (tests/t3-text-gate, tests/plane-shared) splits round-robin into `--ids` jobs at the front of the suite pool (spread across assigned Linux legs, or all parts unsharded). Its counts
are summed under the directory, and it prints its elapsed time from its first part or file to its last. A file its listing finds and no job runs,
a spec named twice, or a file that runs a different number of tests from its listing fails the run. A class or module setup skip leaves its tests
unrun and fails that check.

Both pools run at once. Prints the wall time and, for each failure, its name and its full output.
Exits 1 if anything fails, including a per-test directory whose tests cannot be listed or are empty.
"""
import argparse
import concurrent.futures as cf
import glob
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import time

TEST_PROCESSES = 16

nightly = os.environ.get("CI_NIGHTLY_EVENTS")
if nightly:
    import runpy
    command = runpy.run_path(os.path.join(os.path.dirname(os.path.abspath(__file__)), "nightly_result.py"))["command"]


def read(path):
    with open(path) as f:
        return f.read()


def available_cpus(cgroup="/sys/fs/cgroup", env=os.environ):
    """CI_PAR_JOBS (a positive integer) wins. Otherwise the CPUs this process may use: the smallest of the cgroup CPU quota (rounded up), the affinity mask and os.cpu_count().
    A CPU reservation alone leaves the pool free to use all CPUs in the affinity mask."""
    forced = env.get("CI_PAR_JOBS", "")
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
loader = unittest.TestLoader()
suite = loader.discover('.', pattern=pattern)
if loader.errors:
    for err in loader.errors:
        sys.stderr.write(err + "\\n")
    sys.exit(1)
def cases(suite):
    for t in suite:
        if isinstance(t, unittest.TestSuite):
            yield from cases(t)
        else:
            yield t
for test in cases(suite):
    if len(sys.argv) < 3:
        print(test.id())
        continue
    cls = type(test)
    module = sys.modules[cls.__module__]
    if hasattr(module, "setUpModule") or hasattr(module, "tearDownModule"):
        group = cls.__module__
    elif any("setUpClass" in base.__dict__ or "tearDownClass" in base.__dict__ for base in cls.__mro__ if base is not unittest.TestCase):
        group = cls.__module__ + "." + cls.__qualname__
    else:
        group = test.id()
    print(group, test.id())
"""


def list_tests(d, pattern="test*.py", *, grouped=False):
    """The test ids `discover -s d -p pattern` finds, or raise with the listing's output."""
    r = subprocess.run([sys.executable, "-c", LIST_TESTS, pattern, *(["groups"] if grouped else [])], cwd=d, capture_output=True, text=True)
    if r.returncode or not r.stdout.strip():
        raise RuntimeError(f"could not list tests in {d} (exit {r.returncode}):\n{r.stdout}{r.stderr}")
    if grouped:
        groups = {}
        for row in r.stdout.splitlines():
            key, tid = row.split(" ", 1)
            groups.setdefault(key, []).append(tid)
        return list(groups.values())
    return r.stdout.split()


def folder_parts(d, n):
    """Keep shared fixture lifetimes intact. Balance independent groups by case count."""
    groups = list_tests(d, grouped=True)
    parts = [[] for _ in range(n)]
    for group in sorted(groups, key=len, reverse=True):
        min(parts, key=len).extend(group)
    return [tid for group in groups for tid in group], parts


def folder_outcomes(ids, events):
    """unittest counts a skipped setup once and never starts the methods under it."""
    pending = set(ids)
    ran = 0
    for tid, outcome in events:
        fixture = re.fullmatch(r"setUp(?:Class|Module) [(](.+)[)]", tid) if outcome == "skip" else None
        if fixture:
            covered = {name for name in pending if name.startswith(fixture[1] + ".")}
            if not covered:
                return -1
            pending -= covered
        elif tid in pending:
            pending.remove(tid)
            ran += 1
        else:
            return -1
    return -1 if pending or len(set(ids)) != len(ids) else ran


# Sum of case durations in the four-CPU run at 6a5ef6a99, with the measured plane-sync scenario replacing the old one in stewards.
# These weights set only the order. Every test file runs, including new ones, which get the mean weight.
MEASURED_SECONDS = {
    "tests/t3-workflows": {
        "test_allowance_warning.py": 10.695,
        "test_ask_owner.py": 23.345,
        "test_bars.py": 2.641,
        "test_coordinator_clear.py": 10.909,
        "test_decision.py": 23.389,
        "test_decision_cli.py": 26.62,
        "test_gate_park.py": 6.461,
        "test_gate_tracking.py": 0.212,
        "test_land_workflow.py": 93.6,  # hosted linux-2 on PR 2056, before splitting
        "test_node_worker.py": 1.196,
        "test_open_items.py": 33.166,
        "test_schedule_approval.py": 1.162,
        "test_t3_workflows.py": 188.577,
        "test_t3_workflows_gate_and_watchdog.py": 206.923,
        "test_t3_workflows_stewards.py": 19.116,
        "test_vouch_workflow.py": 189.311,
        "test_watchdog_open_items.py": 0.0,
    },
}


# Per-class case seconds for the two CLASS_SPLIT files, from the four-CPU step-a receipt (721279c2d207, kgate job 20261214T195647Z-3a844a; the
# sum of each class's case durations). These weights set the order of the class jobs and how their classes are packed into groups (change_path_jobs). A class it does not list counts as the mean of those it lists.
MEASURED_CLASS_SECONDS = {
    "test_t3_workflows.T3WorkflowsTests": 130.524,
    "test_vouch_workflow.VouchWorkflow": 14.515,
    "test_t3_workflows.SuiteReceiptTests": 9.679,
}


CLASS_SPLIT = ("test_vouch_workflow.py", "test_t3_workflows.py")   # each of these files runs as one job per group of its classes (change_path_jobs): one job per group, packed first-fit so no group's table weight exceeds the heaviest class weight; classes keep their listing order; each group's process pays its cold setup once
LAND_FILE = "test_land_workflow.py"
LAND_CLASS = "test_land_workflow.Land"
LAND_GROUPS = 16   # 16 round-robin parts of Land spread across the four workflow legs (linux-4, linux-2, linux-3 and linux-8), and 16 by default in unsharded runs


def pack_class_groups(weights, cap):
    """First-fit decreasing over one CLASS_SPLIT file's classes. weights is [(weight, listing index)]. Each class, heaviest first (a tie goes to the
    earlier class in the listing), joins the first group whose total stays at most cap, else opens a new group, so a class heavier than cap has a
    group of its own. Returns the groups as lists of listing indexes, each in listing order."""
    groups = []   # [total weight, [listing index, ...]]
    for w, n in sorted(weights, key=lambda c: (-c[0], c[1])):
        group = next((g for g in groups if g[0] + w <= cap), None)
        if group is None:
            group = [0.0, []]
            groups.append(group)
        group[0] += w
        group[1].append(n)
    return [sorted(members) for _, members in groups]


def group_by_class(ids):
    """Group test ids by module.Class while keeping listing order."""
    owners = {}
    for t in ids:
        owners.setdefault(t.rsplit(".", 1)[0], []).append(t)
    return owners


def round_robin_class_parts(f, cls, members, groups):
    """Yield (suffix, [ids]) for non-empty round-robin parts of one class."""
    short = cls.split(".", 1)[1]
    for k in range(groups):
        part = members[k::groups]
        if part:
            yield f"{f}#{short}/{k + 1}", part


def change_path_jobs(d, files, land_groups=LAND_GROUPS):
    """The change path's jobs, heaviest first: one per file, for LAND_FILE LAND_GROUPS round-robin parts of Land plus one job per other class,
    and for a CLASS_SPLIT file one per group of its classes, SUITE:FILE#A+B. An empty file keeps its file job so the runner rejects zero tests.
    CLASS_SPLIT classes are packed by pack_class_groups under the heaviest class weight, keeping listing order so the group's one process pays
    the cold setup once. A file job weighs MEASURED_SECONDS, a Land part weighs SHARD_JOB_SECONDS, and a class group weighs the sum of its
    MEASURED_CLASS_SECONDS (unlisted: the mean of its table). Returns {job name: [ids]}; every listed id is in exactly one job."""
    seconds = MEASURED_SECONDS[d]
    mean = sum(seconds.values()) / len(seconds)
    class_mean = sum(MEASURED_CLASS_SECONDS.values()) / len(MEASURED_CLASS_SECONDS)
    cap = max(MEASURED_CLASS_SECONDS.values())
    weighed = []   # (weight, name, ids)
    for spec in module_specs(d):
        f = spec.split(":", 1)[1]
        ids = files.get(f, [])
        if not ids or (f != LAND_FILE and f not in CLASS_SPLIT):
            weighed.append((seconds.get(f, mean), spec, ids))
            continue
        owners = group_by_class(ids)   # class -> its ids; the classes are in listing order, as discover lists them
        if f == LAND_FILE:
            for cls, members in owners.items():
                if cls == LAND_CLASS:
                    for suffix, part in round_robin_class_parts(f, cls, members, land_groups):
                        weighed.append((SHARD_JOB_SECONDS.get(suffix, mean), f"{d}:{suffix}", part))
                else:
                    short = cls.split(".", 1)[1]
                    weighed.append((class_mean, f"{spec}#{short}", members))
            continue
        names = list(owners)
        cls_weight = [MEASURED_CLASS_SECONDS.get(c, class_mean) for c in names]
        for members in pack_class_groups([(w, n) for n, w in enumerate(cls_weight)], cap):
            group = [names[n] for n in members]
            label = "+".join(c.split(".", 1)[-1] for c in group)
            weighed.append((sum(cls_weight[n] for n in members), f"{spec}#{label}", [t for c in group for t in owners[c]]))
    return {name: ids for _, name, ids in sorted(weighed, key=lambda w: (-w[0], w[1]))}


def change_path_listing(d):
    """List all workflow tests and write one id file per job."""
    files = module_ids(d)
    idir = os.path.join(os.environ.get("TMPDIR") or "/tmp", f"ci-par-ids-{os.getpid()}")
    os.makedirs(idir, exist_ok=True)
    idfiles = {}
    jobs = change_path_jobs(d, files)
    for n, (spec, ids) in enumerate(jobs.items()):
        path = os.path.join(idir, f"{n}.ids")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("".join(t + "\n" for t in ids))
        idfiles[spec] = path
    return {d: files}, idfiles, idir, jobs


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


def run(cmd, cwd, job=None):
    """Run cmd and return (rc, output, secs). A job's output ends only when every process holding its pipe exits, so a test that
    leaves a background process behind holds the pass open with no CPU in use. When the pipe outlives the job by over 2 s, name the
    holders in HELD, so the stall is visible instead of silent."""
    start = time.monotonic()
    if os.environ.get("CI_NIGHTLY_EVENTS") and cmd[1:3] == ["-m", "unittest"]:
        cmd = [cmd[0], os.path.join(os.path.dirname(os.path.abspath(__file__)), "nightly_result.py"), *cmd[3:]]
    p = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if nightly:
        command(p.pid, job)
    inode = os.fstat(p.stdout.fileno()).st_ino
    chunks = []
    reader = threading.Thread(target=lambda: chunks.append(p.stdout.read()), daemon=True)
    reader.start()
    p.wait()
    exited = time.monotonic()
    if nightly:
        command(p.pid, job, p.returncode)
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


def ids_run(output, planned):
    """The planned test ids that `python3 -m unittest -v` names in its output (`test_a (module.Class.test_a) ... ok`, or the docstring on the next
    line), in planned order. A test can echo a verbose child run, so a name that was not planned is not this run's test."""
    named = {tid for _, tid in re.findall(r"^(\w+) \(((?:\w+\.)+\1)\)", output, re.M)}
    return [tid for tid in planned if tid in named]


SHARD_DIR = "tests/t3-workflows"
SHARD_CRASH_JOB = "tests/t3-workflows:test_t3_workflows_gate_and_watchdog.py#crash"
CRASH_ID = "test_t3_workflows_gate_and_watchdog.T3WorkflowsTests.test_watchdog_is_crash_aware_and_logs_every_scan_first"
SHARD_GROUPS = 4
# Measured GitHub Actions job durations (median seconds across green runs 51729890981, 51788914507, 51789708900).
# Checked in so sharding has no runtime dependency on external logs.
SHARD_JOB_SECONDS = {
    "test_agent_cases_workflow.py": 15.9,
    "test_allowance_warning.py": 16.6,
    "test_ask_owner.py": 11.3,
    "test_bars.py": 1.8,
    "test_coordinator_clear.py": 9.7,
    "test_count_days.py": 0.5,
    "test_decision.py": 26.1,
    "test_decision_cli.py": 13.6,
    "test_gate_park.py": 2.9,
    "test_gate_tracking.py": 0.3,
    "test_land_workflow.py#CausedBy": 0.4,
    "test_land_workflow.py#Land/1": 37.7,
    "test_land_workflow.py#Land/2": 60.7,
    "test_land_workflow.py#Land/3": 75.1,
    "test_land_workflow.py#Land/4": 29.1,
    "test_land_workflow.py#Land/5": 44.0,
    "test_land_workflow.py#Land/6": 53.7,
    "test_land_workflow.py#Land/7": 40.4,
    "test_land_workflow.py#Land/8": 40.0,
    "test_land_workflow.py#Land/9": 49.2,
    "test_land_workflow.py#Land/10": 28.4,
    "test_land_workflow.py#Land/11": 34.0,
    "test_land_workflow.py#Land/12": 42.5,
    "test_land_workflow.py#Land/13": 24.5,
    "test_land_workflow.py#Land/14": 50.7,
    "test_land_workflow.py#Land/15": 72.5,
    "test_land_workflow.py#Land/16": 80.1,
    "test_land_workflow.py#ReviewRecord": 5.4,
    "test_late_relay_notice.py": 10.3,
    "test_lookback_jobs.py": 6.6,
    "test_node_worker.py": 2.2,
    "test_open_items.py": 8.0,
    "test_phone_notice.py": 10.0,
    "test_schedule_approval.py": 0.9,
    "test_t3_workflows.py#SuiteReceiptTests": 4.4,
    "test_t3_workflows.py#T3WorkflowsTests/1": 0.5,
    "test_t3_workflows.py#T3WorkflowsTests/2": 0.1,
    "test_t3_workflows.py#T3WorkflowsTests/3": 0.7,
    "test_t3_workflows.py#T3WorkflowsTests/4": 0.1,
    "test_t3_workflows_gate_and_watchdog.py#T3WorkflowsTests/1": 1.9,
    "test_t3_workflows_gate_and_watchdog.py#T3WorkflowsTests/2": 1.1,
    "test_t3_workflows_gate_and_watchdog.py#T3WorkflowsTests/3": 1.0,
    "test_t3_workflows_gate_and_watchdog.py#T3WorkflowsTests/4": 0.7,
    "test_t3_workflows_gate_and_watchdog.py#crash": 11.8,
    "test_t3_workflows_stewards.py": 25.9,
    "test_vouch_workflow.py#VouchWorkflow": 22.8,
    "test_watchdog_leads.py": 4.7,
    "test_watchdog_lost_notices.py": 7.6,
    "test_watchdog_open_items.py": 0.5,
    "test_watchdog_relay_notice.py": 1.1,
    "test_watchdog_tells.py": 5.6,
}

# Spread the seat-models tests across the existing fork pool.
# Leg 1 has Node/Bun and the explicit --split, --shards and --per-test work.
# Leg 3 warms Chromium for shx. Leg 7 installs PowerShell for agent-desktop, mise for MISE_SUITES, and the system packages.
# The count is written here, in ci.yml's matrix, in ci-reuse.py and in README.md; tests/ci-par fails when they differ.
LINUX_LEGS = 11
# Four existing Linux legs share tests/t3-workflows. Legs 3 and 8 also run browser/shx work
# (and leg 3 warms Chromium before ci-par starts), so WORKFLOW_BASE_LOADS offsets their
# non-workflow load (core-second equivalents from GitHub runs 51729890981, 51788914507, 51789708900).
WORKFLOW_LEGS = {4: 1, 2: 2, 3: 3, 8: 4}
WORKFLOW_BASE_LOADS = {1: 14.0, 2: 5.0, 3: 162.0, 4: 78.0}
PACKAGE_LEG = 7   # the one leg where ci.yml installs zsh, lsof, rsync, sshd and bwrap. A call on another leg fails it (scripts/ci-package-stand-ins.sh)
UNLOCK_SUITE = "tests/omarchy-remote-unlock"
PACKAGE_SUITES = ("tests/agent-desktop", "tests/agent-browser", "tests/agent-docker", "tests/agent-host", "tests/agent-scratch", "tests/le-verify-clean",
                  UNLOCK_SUITE, "tests/ssh-probe", "tests/t3-nightly", "tests/worktree-reap", "tests/zshenv-op-token")
# Tests that skip without mise; scripts/ci-linux.sh installs it on the leg that has them. The Mac job runs the rest of tests/mise.
MISE_SUITES = ("tests/mise:test_install_rust.py", "tests/mise:test_install_pi_mise_copy.py", "tests/mise:test_setup_record_real_mise.py", "tests/agent-kit-switch", "tests/antigravity", "tests/container-mode")
BROWSER_DIR = "tests/running-a-design-trial"
TEXT_GATE_DIR = "tests/t3-text-gate"
TEXT_GATE_PARTS = 12
PLANE_SHARED_DIR = "tests/plane-shared"
PLANE_SHARED_PARTS = 4
DEDICATED = {
    2: ("tests/rules",),
    3: ("tests/shx",),
    4: ("tests/release-skills",),
    5: ("tests/run-and-wake", "tests/agent-check", PLANE_SHARED_DIR),
    6: ("tests/seat-models", "tests/ci-par", "tests/t3-hook"),
    PACKAGE_LEG: (*PACKAGE_SUITES, "tests/agent-kill-guard", *MISE_SUITES),
    8: (BROWSER_DIR, "tests/fleet-view"),
    9: (TEXT_GATE_DIR,),
}
# Leg -> (parts, directory, the parts this leg runs). The page loads are part 1 of BROWSER_DIR (fresh_parts), the longest job of the run, so leg 8
# runs them without the other browser tests. Those run on leg 3.
SHARDED = {
    3: (4, BROWSER_DIR, (2, 3, 4)),
    5: (4, "tests/agent-check", (1, 2, 3, 4)),
    6: (3, "tests/ci-par", (1, 2, 3)),
    8: (4, BROWSER_DIR, (1,)),
}
# Suites split round-robin into N --ids jobs at the front of the one suite pool (ci-par-suites.py), so their parts share the pool's CPU cap
# with ordinary suites instead of starting a second CPU-bound pool. Each entry is (total parts, {leg: (1-based parts for that leg)});
# unsharded runs run all N parts. TEXT_GATE_DIR places its four heaviest parts (measured post-#2673 in run 51797000309) on leg 5 (lightest leg)
# and lighter parts on legs 9 and 10. PLANE_SHARED_DIR keeps both DoneRule parts (1 and 4) on leg 5 so its shared venv builds once, and puts parts 2 and 3 on leg 3.
POOLED_SHARDS = {
    TEXT_GATE_DIR: (TEXT_GATE_PARTS, {5: (3, 5, 6, 8), 9: (4, 9, 11, 12), 10: (1, 2, 7, 10)}),
    PLANE_SHARED_DIR: (PLANE_SHARED_PARTS, {5: (1, 4), 3: (2, 3)}),
}
HOSTED_PARTS = {"tests/seat-models": 4}
PAGE_LOAD_TEST = ("test_check_design.CheckDesignTest."
                  "test_with_a_real_browser_every_load_found_in_review_fails_and_every_valid_page_passes")


def fresh_parts(ids, n):
    """Start the multi-page browser check alone. Spread all other ids round-robin."""
    first = []
    if n > 1 and PAGE_LOAD_TEST in ids:
        ids = ids.copy()
        ids.remove(PAGE_LOAD_TEST)
        first = [[PAGE_LOAD_TEST]]
        n -= 1
    return first + [ids[k::n] for k in range(n)]


def check_parts(ids, parts, n):
    """Refuse a split that is not n parts (a part past n is on no leg) with every id in exactly one of them. A part may be empty."""
    if len(parts) != n or sorted(i for part in parts for i in part) != sorted(ids):
        raise RuntimeError(f"the split is not {n} parts with each of the {len(ids)} tests in exactly one: "
                           f"{len(parts)} parts with {sum(map(len, parts))} tests")


def linux_pools(specs, flagged=(), dedicated=DEDICATED, sharded=SHARDED, workflow=WORKFLOW_LEGS, pooled_shards=POOLED_SHARDS):
    """Deal the slowest-first list once. Each runner computes the same partition. `flagged` are the suites given with a flag, which leg 1 runs."""
    named = [*flagged, *specs]
    folders = [s.partition(":")[0] for s in named]
    twice = {s for s in named if named.count(s) > 1 or (s in folders and folders.count(s) > 1)}   # a folder whole, and again whole or in part
    if twice:
        raise ValueError(f"given more than once, so its tests would run twice: {', '.join(sorted(twice))}")
    if SHARD_DIR not in specs:
        raise ValueError("expected suite names including " + SHARD_DIR)
    pooled_legs = [leg for _, by_leg in pooled_shards.values() for leg in by_leg]
    for leg in (*dedicated, *sharded, *workflow, *pooled_legs):   # leg 1 and a leg that does not exist never read these tables
        if leg not in range(2, LINUX_LEGS + 1):
            raise ValueError(f"DEDICATED, SHARDED, WORKFLOW_LEGS and POOLED_SHARDS take legs 2 to {LINUX_LEGS}, not {leg}")
    if len(workflow) < 2 or sorted(workflow.values()) != list(range(1, len(workflow) + 1)):
        raise ValueError(f"WORKFLOW_LEGS must assign shards 1 to {len(workflow)} (at least 2) exactly once")
    pools = {n: list(dedicated.get(n, ())) for n in range(1, LINUX_LEGS + 1)}
    pinned = {s for group in pools.values() for s in group}
    rest = [s for s in specs if s not in pinned and s != SHARD_DIR]
    # Deal the heaviest 6 ordinary suites across 9/10/11 first, then share the rest across 9/10/11/6:
    # with tests/plane-shared moved off leg 6 into POOLED_SHARDS, leg 6 has room to lighten legs 9/10/11.
    order = (9, 10, 11)
    shared = (9, 10, 11, 6)
    heavy_first = 2 * len(order)
    for i, spec in enumerate(rest):
        target = order[i % len(order)] if i < heavy_first else shared[(i - heavy_first) % len(shared)]
        pools[target].append(spec)
    if sorted(s for group in pools.values() for s in group) != sorted(set(specs) - {SHARD_DIR}):
        raise ValueError("Linux pool assignment does not cover the suite list exactly once")
    for d in {d for _, d, _ in sharded.values()}:
        rows = {leg: (n, ks) for leg, (n, dd, ks) in sharded.items() if dd == d}
        counts_of = {n for n, _ in rows.values()}
        if len(counts_of) != 1 or not all(ks for _, ks in rows.values()) or sorted(k for _, ks in rows.values() for k in ks) != list(range(1, counts_of.pop() + 1)):
            raise ValueError(f"the Linux legs do not run each part of {d} exactly once, or one has no part")
        if not any(d in dedicated.get(leg, ()) for leg in rows):
            raise ValueError(f"{d} is in SHARDED, but no leg with a part of it has it in DEDICATED, so a leg would run it whole as well")
    for d, (n, by_leg) in pooled_shards.items():
        if n < 1 or not by_leg or not all(ks for ks in by_leg.values()) or sorted(k for ks in by_leg.values() for k in ks) != list(range(1, n + 1)):
            raise ValueError(f"the Linux legs do not run each part of {d} exactly once, or one has no part")
        if not any(d in dedicated.get(leg, ()) for leg in by_leg):
            raise ValueError(f"{d} is in POOLED_SHARDS, but no leg with a part of it has it in DEDICATED, so a leg would run it whole as well")
    return pools


class ShardFail(Exception):
    """A workflow shard did not execute its assigned tests."""


def shard_jobs(files):
    """{job name: (weight, [ids])} for every id of tests/t3-workflows, each id in exactly one job. The crash case is a job alone. Land splits
    round-robin into LAND_GROUPS (16) jobs and the non-crash methods of the two T3WorkflowsTests classes split round-robin into SHARD_GROUPS (4)
    jobs each (listing order); every other class is one job, and every other file is one job.
    Each job weighs SHARD_JOB_SECONDS, falling back to the table mean."""
    shard_mean = sum(SHARD_JOB_SECONDS.values()) / len(SHARD_JOB_SECONDS)

    def weight(suffix):
        return SHARD_JOB_SECONDS.get(suffix, shard_mean)

    jobs = {SHARD_CRASH_JOB: (weight("test_t3_workflows_gate_and_watchdog.py#crash"), [CRASH_ID])}
    for f in sorted(files):
        ids = [t for t in files[f] if t != CRASH_ID]
        classes = group_by_class(ids)
        split_file = f in ("test_t3_workflows_gate_and_watchdog.py", LAND_FILE)
        if not split_file and f not in ("test_t3_workflows.py", "test_vouch_workflow.py"):
            jobs[f"{SHARD_DIR}:{f}"] = (weight(f), ids)
            continue
        for cls, members in classes.items():
            if cls == LAND_CLASS:
                for suffix, part in round_robin_class_parts(f, cls, members, LAND_GROUPS):
                    jobs[f"{SHARD_DIR}:{suffix}"] = (weight(suffix), part)
            elif f == "test_t3_workflows_gate_and_watchdog.py" or cls == "test_t3_workflows.T3WorkflowsTests":
                for suffix, part in round_robin_class_parts(f, cls, members, SHARD_GROUPS):
                    jobs[f"{SHARD_DIR}:{suffix}"] = (weight(suffix), part)
            else:
                short = cls.split(".", 1)[1]
                suffix = f"{f}#{short}"
                jobs[f"{SHARD_DIR}:{suffix}"] = (weight(suffix), members)
    return jobs


def queue_groups(files, workers):
    """Split jobs heavier than one worker's share, then put the longest pieces first."""
    discovered = [tid for ids in files.values() for tid in ids]
    if workers < 1 or not discovered or len(set(discovered)) != len(discovered):
        raise ShardFail("invalid worker count or empty or duplicate workflow discovery")
    jobs = shard_jobs(files)
    share = sum(weight for weight, _ in jobs.values()) / workers
    pieces = []
    for name, (weight, ids) in jobs.items():
        if not ids:
            raise ShardFail(f"empty workflow group: {name}")
        count = min(len(ids), max(1, math.ceil(weight / share)))
        for index in range(count):
            part = ids[index::count]
            label = name if count == 1 else f"{name}@{index + 1}"
            pieces.append((weight * len(part) / len(ids), label, part))
    groups = {name: ids for _, name, ids in sorted(pieces, key=lambda row: (-row[0], row[1]))}
    if sorted(t for group in groups.values() for t in group) != sorted(discovered):
        raise ShardFail("workflow groups must cover discovery exactly once")
    return groups


def shard_assign(jobs, shards=2, base_loads=None):
    """({job name: shard 1..shards}, {shard: [job names in launch order]}). The crash job is pinned to shard 2 and launches first there. The other jobs are
    dealt longest first into the lightest shard (starting from base_loads, or 0.0), a tie going to the lowest shard number. Each shard then launches its jobs
    by descending weight, ties by name."""
    if shards < 2:
        raise ValueError(f"shards must be at least 2, not {shards}")
    load = {s: 0.0 for s in range(1, shards + 1)}
    if base_loads:
        bad = [k for k in base_loads if k not in load]
        if bad:
            raise ValueError(f"base_loads names unknown shard(s): {bad}")
        for s, val in base_loads.items():
            if val < 0:
                raise ValueError(f"base_loads[{s}] must be non-negative, not {val}")
            load[s] = float(val)
    where = {SHARD_CRASH_JOB: 2}
    load[2] += jobs[SHARD_CRASH_JOB][0]
    for name in sorted(jobs, key=lambda n: (-jobs[n][0], n)):
        if name in where:
            continue
        target = min(range(1, shards + 1), key=lambda s: (load[s], s))
        where[name] = target
        load[target] += jobs[name][0]
    order = {}
    for s in range(1, shards + 1):
        names = sorted((n for n in jobs if where[n] == s and n != SHARD_CRASH_JOB), key=lambda n: (-jobs[n][0], n))
        order[s] = [SHARD_CRASH_JOB] + names if s == 2 else names
    return where, order


def _run_packed(names, ids_by_name, slots):
    """Run the jobs `names` through scripts/ci-par-suites.py's one packed pool, each job's ids from its own id file (so each id gets one event), with
    `slots` processes at a time. Returns (exit code, the pool's output). The id files are always removed. The GitHub shards and the change shards share it."""
    idir = tempfile.mkdtemp(prefix="ci-par-shard-", dir=os.environ.get("TMPDIR") or None)
    try:
        idfiles = {}
        for k, name in enumerate(names):   # one id file per job: the job's ids run by name, one event each
            idfiles[name] = os.path.join(idir, f"{k}.ids")
            with open(idfiles[name], "w", encoding="utf-8") as fh:
                fh.write("".join(t + "\n" for t in ids_by_name[name]))
        cmd = [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "ci-par-suites.py"), str(slots),
               f"--packed={SHARD_DIR}", *[f"--ids={name}={idfiles[name]}" for name in names], *names]
        rc, text, _ = run(cmd, os.getcwd())
    finally:
        for path in (os.path.join(idir, f"{k}.ids") for k in range(len(names))):
            if os.path.exists(path):
                os.unlink(path)
        os.rmdir(idir)
    return rc, text


def run_workflow_shard(n, emit=print, shards=None, base_loads=None):
    """Check the whole partition locally, then prove this leg ran precisely its share."""
    shards = len(WORKFLOW_LEGS) if shards is None else shards
    base_loads = WORKFLOW_BASE_LOADS if base_loads is None else base_loads
    files = module_ids(SHARD_DIR)
    discovered = [tid for ids in files.values() for tid in ids]
    if len(set(discovered)) != len(discovered):
        raise ShardFail("duplicate id in workflow discovery")
    jobs = shard_jobs(files)
    _, order = shard_assign(jobs, shards=shards, base_loads=base_loads)
    if sorted(t for names in order.values() for name in names for t in jobs[name][1]) != sorted(discovered):
        raise ShardFail("workflow jobs must cover discovery exactly once")
    names = order[n]
    assigned = {name: jobs[name][1] for name in names}
    run_workflow_groups(assigned, min(4, available_cpus()), emit)
    emit(f"workflow shard {n}/{shards}: {sum(map(len, assigned.values()))} of {len(discovered)} ids verified")


def run_workflow_groups(assigned, slots, emit=print):
    """Check every job and every test outcome before reporting success."""
    names = list(assigned)
    rc, text = _run_packed(names, assigned, slots)
    if rc:
        raise ShardFail(text)
    records = json.loads(text)
    if not names or sorted(r["suite"] for r in records) != sorted(names):
        raise ShardFail("missing, extra or repeated workflow job")
    for r in records:
        name = r["suite"]
        emit(f"{name}: {r['secs']:.1f}s")
        problem = _change_record_problem(r, assigned[name])
        if problem:
            raise ShardFail(f"{name}: failed or unexpected test outcomes ({problem}).\n{r['out']}")
        emit(f"ids run {name}: {' '.join(assigned[name])}")


def _change_record_problem(r, ids):
    """Why one job's record fails the change shard's checks, or None when it passes: exit 0; events as [id, outcome] pairs with each of the job's ids
    once and every outcome ok; and the job's own Ran line counts its ids with none skipped."""
    if type(r.get("rc")) is not int or r["rc"] != 0:
        return f"exit {r.get('rc')!r}"
    events = r.get("events")
    if not isinstance(events, list) or not all(isinstance(e, list) and len(e) == 2 and all(type(x) is str for x in e) for e in events):
        return "its events are not [id, outcome] pairs"
    if sorted(e[0] for e in events) != sorted(ids):
        return f"its events are not each of its {len(ids)} ids, once"
    if any(e[1] != "ok" for e in events):
        return "an outcome is not ok"
    if type(r.get("out")) is not str or counts(r["out"]) != (len(ids), 0):
        return f"its Ran line does not show {len(ids)} tests with none skipped"
    return None


def run_change_shard(n):
    """One half of tests/t3-workflows for the two-pod change check (AGENT-323, decision #6158): leg n of 2, including all vouch tests. Its jobs are shard_jobs and shard_assign's leg n, run through the same packed pool as the GitHub shards, and every job's events are checked.
    On success it prints one CI-SHARD line, `Ran N tests in S s` and `OK (skipped=0)`, and nothing else at column one. One half alone never passes the suite."""
    start = time.monotonic()
    shard = f"{n}/2"
    detail = ""   # child output, shown indented under a failure
    try:
        files = module_ids(SHARD_DIR)
        discovered = sorted(t for ids in files.values() for t in ids)
        if len(set(discovered)) != len(discovered):
            raise ShardFail("a test id is listed more than once")
        if discovered.count(CRASH_ID) != 1:
            raise ShardFail(f"{CRASH_ID} is not listed exactly once")
        jobs = shard_jobs(files)
        _, order = shard_assign(jobs)
        if jobs[SHARD_CRASH_JOB][1] != [CRASH_ID] or order[2][0] != SHARD_CRASH_JOB:
            raise ShardFail("the crash case is not a job of its own, first on shard 2")
        names = order[n].copy()
        assigned = sorted(t for name in names for t in jobs[name][1])
        ids_by_name = {name: jobs[name][1] for name in names}
        run_names = [name for name in names if name in ids_by_name]
        if not run_names:
            raise ShardFail("this leg has no tests to run")
        rc, text = _run_packed(run_names, ids_by_name, min(4, available_cpus()))
        if rc:
            detail = text
            raise ShardFail(f"the packed pool exited {rc}")
        try:
            records = json.loads(text)
        except ValueError:
            detail = text
            raise ShardFail("the packed pool's output is not JSON")
        if not isinstance(records, list) or not all(isinstance(r, dict) for r in records):
            detail = text
            raise ShardFail("the packed pool's output is not a list of records")
        if not all(type(r.get("suite")) is str for r in records) or sorted(r["suite"] for r in records) != sorted(run_names):
            raise ShardFail("the packed pool did not give exactly one record for each job it launched")
        for r in records:
            problem = _change_record_problem(r, ids_by_name[r["suite"]])
            if problem:
                detail = r.get("out") if type(r.get("out")) is str else ""
                raise ShardFail(f"job {r['suite']}: {problem}")
        executed = sorted([e[0], e[1]] for r in records for e in r["events"])
        ran_ids = [e[0] for e in executed]
        if ran_ids != assigned:
            raise ShardFail("the tests run are not this leg's assigned tests, each once")
        wall = time.monotonic() - start
    except Exception as e:   # every failure is reported the same way; _run_packed has already removed its id files
        reason = str(e) if isinstance(e, ShardFail) else type(e).__name__
        if not isinstance(e, ShardFail):
            detail = str(e)
        if detail:
            print("\n".join("  " + line for line in detail.splitlines()))
        print(f"FAILED (change shard {shard}: {reason})")
        return 1
    line = {"shard": shard, "discovered": discovered, "assigned": assigned, "executed": executed, "excluded": [], "public": []}
    print("CI-SHARD " + json.dumps(line, separators=(",", ":")))
    print(f"Ran {len(executed)} tests in {wall:.3f}s")
    print("OK (skipped=0)")
    sys.stdout.flush()
    return 0


def format_task_timings(results, wall):
    """Lines showing every timed task slowest first, plus summed overlapping task seconds vs elapsed time."""
    serial = sum(r[3] for r in results)
    diff = serial - wall
    ordered = sorted(results, key=lambda r: (-r[3], r[0]))
    lines = [f"task timings (slowest first; summed overlapping task seconds {serial:.1f}s vs elapsed {wall:.1f}s, diff {diff:+.1f}s):"]
    lines.extend(f"  {r[0]}: {r[3]:.1f}s" for r in ordered)
    return lines


def arg_parser():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--folder", action="append", metavar="DIR", help="split one whole folder over the available suite workers")
    ap.add_argument("--per-test", action="append", default=[], metavar="DIR")
    ap.add_argument("--split", nargs=2, action="append", default=[], metavar=("N", "DIR"))
    ap.add_argument("--shards", nargs=2, action="append", default=[], metavar=("N", "DIR"))
    ap.add_argument("--hold", action="append", default=[], metavar="ID")
    ap.add_argument("--hold-file", metavar="FILE")
    ap.add_argument("--change-path", action="append", metavar="DIR", help="run every test in tests/t3-workflows alone")
    ap.add_argument("suites", nargs="*", metavar="SUITE[:PATTERN]")
    return ap


def flagged_suites(args):
    return [*args.per_test, *(spec for _, spec in args.split), *(d for _, d in args.shards)]


def nightly_run(job, args):
    if job == "tests/kgate":
        commands = [([sys.executable, "-m", "unittest", "-v", tid], job) for tid in args]
    elif args[0] == "node" and "--test" in args and "--test-isolation=none" not in args:
        first = args.index("--test") + 1
        commands = [(args[:first - 1] + ["--test-isolation=none", "--test", path], os.getcwd()) for path in args[first:]]
    else:
        commands = [(args, os.getcwd())]
    with cf.ThreadPoolExecutor() as pool:
        results = [pool.submit(run, cmd, cwd, job) for cmd, cwd in commands]
        status = 0
        for result in results:
            code, output, _ = result.result()
            sys.stdout.write(output)
            if code:
                status = code if code > 0 else 128 - code
        return status


def main():
    if sys.argv[1:2] == ["--nightly-run"] and os.environ.get("CI_NIGHTLY_EVENTS"):
        return nightly_run(sys.argv[2], sys.argv[3:])
    # Taken before any child starts, so no child (or nested ci-par run) inherits a shard name. Unsharded runs set none, so they pop nothing.
    pool_shard = os.environ.pop("CI_POOL_SHARD", "")
    if any(a.startswith("--change-shard") for a in sys.argv[1:]):   # the two-pod change check: exactly one of two argument lists, and no shard environment
        argv = sys.argv[1:]
        if argv not in (["--change-shard", "1/2", SHARD_DIR], ["--change-shard", "2/2", SHARD_DIR]) or pool_shard:
            print("FAILED (--change-shard takes exactly 1/2 or 2/2 and tests/t3-workflows, nothing else)")
            return 2
        return run_change_shard(int(argv[1][0]))
    ap = arg_parser()
    args = ap.parse_intermixed_args()   # test-changed puts suites after a flag too
    if args.folder:
        if pool_shard or len(args.folder) != 1 or args.suites or flagged_suites(args) or args.change_path or ":" in args.folder[0]:
            ap.error("--folder takes one whole suite without other selections")
        args.suites = args.folder
    # Both spellings of the standalone workflow command use the same folder
    # plan. Resolve the caller's path before switching to checkout-relative job names.
    root = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    if (not pool_shard and len(args.suites) == 1 and not flagged_suites(args)
            and os.path.isdir(args.suites[0])
            and os.path.realpath(args.suites[0]) == os.path.realpath(os.path.join(root, SHARD_DIR))):
        os.chdir(root)
        args.folder = args.suites = [SHARD_DIR]
    if len(args.shards) > 1:
        ap.error(f"--shards takes one folder, not {len(args.shards)}: {' '.join(d for _, d in args.shards)}")
    flagged = flagged_suites(args)
    args.shards = args.shards[0] if args.shards else None
    args.parts = None   # with --shards: the parts to run (None: all of them); a Linux leg's SHARDED row sets it
    change = args.change_path is not None
    if change:
        if args.change_path != ["tests/t3-workflows"] or args.suites or args.per_test or args.split or args.shards or args.hold or args.hold_file is not None:
            ap.error("--change-path takes exactly one suite, tests/t3-workflows, and no other option")
        args.suites = args.change_path
    if args.hold_file:
        try:
            args.hold += [line.strip() for line in open(args.hold_file) if line.strip()]
        except OSError as e:
            ap.error(f"--hold-file: {e}")
    if args.hold and not args.shards:
        ap.error("--hold and --hold-file need --shards")
    if any(not (n.isdigit() and int(n) > 0) for n, _ in args.split):
        ap.error("--split N must be a positive integer")
    split_dirs = [spec.partition(":")[0] for _, spec in args.split]
    if len(split_dirs) != len(set(split_dirs)):
        ap.error(f"--split names a folder twice, so its tests would run twice: {' '.join(split_dirs)}")
    if args.shards and not (args.shards[0].isdigit() and int(args.shards[0]) > 0):
        ap.error("--shards N must be a positive integer")
    wf_lines = []
    wf_exec = None
    wf_future = None
    args.pooled_parts = {d: (n, tuple(range(1, n + 1))) for d, (n, _) in POOLED_SHARDS.items()}
    if pool_shard:
        if change or pool_shard not in {f"{n}/{LINUX_LEGS}" for n in range(1, LINUX_LEGS + 1)}:
            ap.error(f"invalid CI_POOL_SHARD: {pool_shard}")
        leg = int(pool_shard.split("/")[0])
        try:
            args.suites = linux_pools(args.suites, flagged)[leg]
        except ValueError as exc:
            print(f"FAIL {SHARD_DIR}: {exc}")
            return 1
        args.pooled_parts = {}
        for d, (n, by_leg) in POOLED_SHARDS.items():
            if leg in by_leg:
                args.pooled_parts[d] = (n, by_leg[leg])
                if d not in args.suites:
                    args.suites.append(d)
        if leg in WORKFLOW_LEGS:
            wf_exec = cf.ThreadPoolExecutor(max_workers=1)
            wf_future = wf_exec.submit(run_workflow_shard, WORKFLOW_LEGS[leg], wf_lines.append)
        if leg != 1:
            args.per_test = []
            # Browser tests create their scratch log at import. Use fresh interpreters
            # so concurrent groups cannot read one another's log entries.
            args.shards, args.hold = None, []
            if leg in SHARDED:
                n, d, args.parts = SHARDED[leg]
                args.shards = (str(n), d)
                args.suites = [spec for spec in args.suites if spec != d]
            args.split = [(str(HOSTED_PARTS[spec]), spec) for spec in args.suites if spec in HOSTED_PARTS]
            args.suites = [spec for spec in args.suites if spec not in HOSTED_PARTS]
        print(f"Linux shard {pool_shard}: {args.suites}, split {args.split}", flush=True)
    wf_exc = None
    try:
        pool_rc = _run_pool(args, change)
    finally:
        if wf_exec is not None:
            wf_exec.shutdown(wait=True)
            wf_exc = wf_future.exception()
            for line in wf_lines:
                print(line)
            if wf_exc is not None:
                print(f"FAIL {SHARD_DIR}: {type(wf_exc).__name__}: {wf_exc}")
    if wf_exc is not None:
        return 1
    return pool_rc


FOCUSED_SUITES = ("tests/git-credential", "tests/distilling-requirements", "tests/words-check", "tests/pr-open")


def _run_pool(args, change):
    start = time.monotonic()
    wide = os.environ.pop("KGATE_WIDE_POOL", "") == "1"
    unpack = args.folder or (wide and not change)
    # Comparing the standalone workflow suite at fixed widths must count the same names once.
    check_unique = wide or args.folder == [SHARD_DIR]
    n_suites = len(args.suites)   # the suites named on the command line: a measured suite counts once, however many files it runs
    change_expect, change_idfiles, change_idir, change_spec_ids = {}, {}, None, {}
    if change:
        try:
            change_expect, change_idfiles, change_idir, change_spec_ids = change_path_listing(args.suites[0])
        except RuntimeError as e:
            print(f"FAILED (change path selection: {e})")
            return 1
    change_d = args.suites[0] if change else None
    failures = []   # (name, secs, output) for work that never started
    full_expect, full_idfiles, full_idir, listed_failed = {}, {}, None, set()   # full mode: a measured suite's {FILE: ids} from one listing, and id files for its whole-class jobs
    measured = {}   # a measured suite's directory -> its SUITE:FILE specs, heaviest first
    split_groups = {}   # a POOLED_SHARDS directory -> its part job names
    split_front = []   # POOLED_SHARDS part job names, placed at the front of the suite pool
    expanded = []

    def write_full_idfile(job_name, job_ids):
        nonlocal full_idir
        if not full_idir:
            full_idir = os.path.join(os.environ.get("TMPDIR") or "/tmp", f"ci-par-ids-{os.getpid()}")
            os.makedirs(full_idir, exist_ok=True)
        path = os.path.join(full_idir, f"{len(full_idfiles)}.ids")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("".join(t + "\n" for t in job_ids))
        full_idfiles[job_name] = path
        change_spec_ids[job_name] = job_ids

    parallel_parity = wide and "tests/harness-parity" in args.suites
    if parallel_parity:
        os.environ["KGATE_PARITY_WORKERS"] = str(SUITE_PROCESSES)

    def split_suite(spec, n, wanted_parts):
        if spec in split_groups:
            failures.append((spec, 0.0, "named more than once"))
            return
        try:
            if args.folder or (parallel_parity and spec == "tests/harness-parity"):
                ids, parts = folder_parts(spec, n)
            else:
                ids = list_tests(spec)
                parts = [ids[k::n] for k in range(n)]
            check_parts(ids, parts, n)
        except RuntimeError as e:
            failures.append((spec, 0.0, str(e)))
        else:
            job_names = []
            for k, part in enumerate(parts):
                if k + 1 not in wanted_parts:
                    continue
                if part:
                    job_name = f"{spec}:part-{k + 1}-of-{n}"
                    write_full_idfile(job_name, part)
                    job_names.append(job_name)
            split_groups[spec] = job_names
            split_front.extend(job_names)

    for spec in args.suites:
        if spec in MEASURED_SECONDS:
            if change:
                measured[spec] = list(change_idfiles)
            else:   # full mode: one listing, made before the jobs are cut (split jobs need their ids); CLASS_SPLIT and LAND_FILE run as # jobs, the others stay one job per file
                try:
                    full_expect[spec] = module_ids(spec)
                except RuntimeError as e:
                    failures.append((spec, 0.0, str(e)))
                    listed_failed.add(spec)
                    measured[spec] = module_specs(spec)
                else:
                    groups = 2 * LAND_GROUPS if unpack and SUITE_PROCESSES > LAND_GROUPS else LAND_GROUPS
                    jobs = change_path_jobs(spec, full_expect[spec], groups)
                    measured[spec] = list(jobs)
                    for name, job_ids in jobs.items():
                        if "#" in name:
                            write_full_idfile(name, job_ids)
            expanded += measured[spec]
        elif args.folder or (parallel_parity and spec == "tests/harness-parity"):
            split_suite(spec, SUITE_PROCESSES, range(1, SUITE_PROCESSES + 1))
        elif not change and spec in args.pooled_parts:
            split_suite(spec, *args.pooled_parts[spec])
        else:
            expanded.append(spec)

    # Count jobs after file and shard expansion. Explicit parallel jobs run in separate pools.
    if not (args.per_test or args.split or args.shards):
        for spec in FOCUSED_SUITES:
            if len(expanded) + len(split_front) >= SUITE_PROCESSES:
                break
            if expanded.count(spec) == 1:
                expanded.remove(spec)
                split_suite(spec, 2, (1, 2))
    args.suites = split_front + expanded
    group_of = {m: d for d, specs in (*measured.items(), *split_groups.items()) for m in specs}   # each expanded job's spec -> its suite directory
    expect = {}   # a measured suite's directory -> {FILE: tests its listing finds}
    spans = {}   # a measured suite's directory -> (first file's start, last file's end), time.monotonic()
    test_count = 0
    expected_parts = {}
    results = []   # (name, rc, output, secs)
    planned = dict(change_spec_ids)   # a result's name -> the ids its process was given or found
    events_by_spec = {}   # a change-path spec -> [[id, outcome]] the child reported, one per id it ran
    with cf.ThreadPoolExecutor(TEST_PROCESSES) as tests_pool, cf.ThreadPoolExecutor(SUITE_PROCESSES) as suite_pool, cf.ThreadPoolExecutor(1) as suites_pool:
        pending = {}

        def submit(name, cmd, cwd, kind, group):
            pool = tests_pool if kind == "fork" else suites_pool if kind == "suites" else suite_pool
            fut = pool.submit(run, cmd, cwd or os.getcwd(), name)
            pending[fut] = (name, group, kind)
            return fut

        def submit_suites(specs):
            if not specs:
                return
            packed = [] if unpack else [f"--packed={d}" for d in measured]
            ids = [f"--ids={spec}={path}" for spec, path in {**change_idfiles, **full_idfiles}.items()]   # the change path runs each listed job's ids by name; full mode does so for its whole-class jobs
            submit("the suite pool", [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "ci-par-suites.py"), str(SUITE_PROCESSES), *packed, *ids, *specs],
                   None, "suites", specs)

        # The SSH caller has three seconds to return. Keep its worker assignment
        # but wait for the other suites, split jobs and per-test jobs to finish.
        submit_suites([s for s in args.suites if s != UNLOCK_SUITE])
        # Each directory's jobs are forked from one process that finds the ids itself (scripts/ci-par-fork.py), so a directory's test modules are imported
        # once, not once to list the ids and again to run them. The jobs start in the order given, so the slow ones still go first.
        fork_py = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ci-par-fork.py")

        def submit_fork(d, pattern, parts, jobs, name, group):
            fut = submit(name, [sys.executable, fork_py, d, pattern, str(parts), str(jobs), name], None, "fork", group)
            forks[fut] = (d, parts)

        forks = {}   # a fork job's future -> its directory
        per_test_jobs = set()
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
                if args.parts and d == BROWSER_DIR and PAGE_LOAD_TEST not in ids:
                    raise RuntimeError(f"no test in {d} is named {PAGE_LOAD_TEST}, which runs alone on its own leg: update PAGE_LOAD_TEST in scripts/ci-par.py")
                listed, ids = len(ids), [i for i in ids if i not in args.hold]
                parts = fresh_parts(ids, n)
                check_parts(ids, parts, n)
            except RuntimeError as e:
                failures.append((d, 0.0, str(e)))
            else:
                method = "with the page loads isolated" if n > 1 and PAGE_LOAD_TEST in ids else "round-robin"
                print(f"{d}: {listed} ids, {len(args.hold)} held, the other {len(ids)} dealt {method} to {n} parts: "
                      + ", ".join(str(len(part)) for part in parts) + (f"; this leg runs {', '.join(map(str, args.parts))}" if args.parts else ""), flush=True)
                shard_parts, shard_ids = [], 0
                for k, part in enumerate(parts):
                    if args.parts and k + 1 not in args.parts:
                        continue
                    shard_ids += len(part)
                    if part:   # no ids would make unittest discover everything in DIR
                        pname = f"{d} [part {k + 1} of {n}]"
                        shard_parts.append(pname)
                        planned[pname] = part
                        submit(pname, [sys.executable, "-m", "unittest", "-v", *part], d, "suite", d)
                expected_parts[d] = (shard_ids, shard_parts)
        expect.update(change_expect)
        expect.update(full_expect)   # full mode's listing, made before the jobs were cut
        for d in measured:   # the listing each file's count is checked against (a directory whose listing failed was reported above)
            if d in expect or d in listed_failed:
                continue
            try:
                expect[d] = module_ids(d)
            except RuntimeError as e:
                failures.append((d, 0.0, str(e)))
        if UNLOCK_SUITE in args.suites:
            cf.wait(pending)
            submit_suites([s for s in args.suites if s == UNLOCK_SUITE])
        for fut in cf.as_completed(pending):
            rc, out, secs = fut.result()
            name, group, kind = pending[fut]
            if kind == "suites":   # the suite runner's answer: one record per suite (a measured suite's files group under its directory)
                try:
                    records = json.loads(out)
                    if rc:
                        raise ValueError("suite runner failed")
                except ValueError:
                    failures += [(spec, secs, f"the suite runner gave no result (exit {rc}):\n{out}") for spec in group]   # a FAIL line per suite, as the gate reads them
                else:
                    if sorted(r["suite"] for r in records) != sorted(group):
                        failures.append(("suite pool", secs, "missing, extra or repeated suite result"))
                    for r in records:
                        if not r["rc"] and not counts(r["out"])[0] and not (args.folder and r.get("events") and counts(r["out"])[1]):
                            failures.append((r["suite"], r["secs"], "ran 0 tests"))
                    results += [(r["suite"], r["rc"], r["out"], r["secs"], group_of.get(r["suite"], r["suite"])) for r in records]
                    planned.update({r["suite"]: r["ids"] for r in records if "ids" in r})
                    events_by_spec.update({r["suite"]: r["events"] for r in records if "events" in r})
                    for r in records:
                        d = group_of.get(r["suite"])
                        if d:
                            lo, hi = spans.get(d, (r["start"], r["end"]))
                            spans[d] = (min(lo, r["start"]), max(hi, r["end"]))
            elif kind == "fork":   # the fork runner's answer: what it found and one record per id (or per part)
                d, requested = forks[fut]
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
                planned.update({r["name"]: r["ids"] for r in answer["results"]})
                parts = [r["name"] for r in answer["results"]]
                if not requested:  # --per-test is an independent request, even if the whole suite was also named.
                    per_test_jobs.update((group, part) for part in parts)
                ran = [counts(r["out"])[0] for r in answer["results"]]
                expected = min(requested or answer["listed"], answer["listed"])
                if (rc or not all(ran) or not parts or len(set(parts)) != len(parts)
                        or len(parts) != expected or sum(ran) != answer["listed"]):
                    failures.append((name, secs, "invalid fork runner results"))
            else:
                results.append((name, rc, out, secs, group))
    wall = time.monotonic() - start
    for group, (listed, parts) in expected_parts.items():
        rows = [(name, counts(out)[0]) for name, _, out, _, key in results if key == group and name in parts]
        if sorted(name for name, _ in rows) != sorted(parts) or sum(n for _, n in rows) != listed or any(not n for _, n in rows):
            failures.append((group, wall, f"incomplete parts: expected {listed} tests, got {rows}"))
    # A measured suite must add up to its listing: each file the listing has gets a job, each job's spec gives exactly one record, and each
    # record runs the tests the listing finds in its file.
    for d, specs in measured.items():
        if d in expect:
            run_files = {spec.split(":", 1)[1].split("#")[0] for spec in specs}
            for f in sorted(set(expect[d]) - run_files):
                failures.append((f"{d}:{f}", 0.0, f"not run: the listing finds {len(expect[d][f])} tests in {f}, and no job runs that file"))
    seen = {}
    discovered = set()
    for name, _, _, _, group in results:
        # unittest discovers aliases too. The same id can even reach two different workers.
        for tid in planned.get(name, ()) if check_unique else ():
            key = ((group, name) in per_test_jobs, group.partition(":")[0], tid)
            if key in discovered:
                failures.append((name, 0.0, f"duplicate test id {tid}"))
            discovered.add(key)
        seen[name] = seen.get(name, 0) + 1
    for spec in group_of:
        if seen.get(spec, 0) != 1:   # a spec named twice on the command line runs twice; a job that gave no record ran zero times
            failures.append((spec, 0.0, f"ran {seen.get(spec, 0)} times, expected once"))
    for name, rc, output, secs, group in results:
        if name in group_of and (group in expect or group in split_groups):
            f = name.split(":", 1)[1]
            ids = change_spec_ids[name] if name in change_spec_ids else expect[group].get(f, [])   # a whole-class or round-robin job has its own ids
            want, ran = len(ids), counts(output)[0]
            if args.folder and group in split_groups:
                if folder_outcomes(ids, events_by_spec.get(name, ())) != ran:
                    failures.append((name, secs, f"incomplete events: expected {want} ids in {f}"))
            elif ran != want:
                failures.append((name, secs, f"incomplete: ran {ran} tests, expected {want} in {f}"))
            elif rc == 0 and group in split_groups and sorted(tid for tid, _ in events_by_spec.get(name, ())) != sorted(ids):
                failures.append((name, secs, f"incomplete events: expected {want} ids in {f}"))

    want = [t for ids in change_expect.get(change_d, {}).values() for t in ids] if change else []
    reconcile = []   # change path: each listed id must have exactly one event, and it must be a pass
    if change:
        got = {}
        for spec in change_idfiles:
            for tid, outcome in events_by_spec.get(spec, []):
                got.setdefault(tid, []).append(outcome)
        for tid in want:
            outs = got.pop(tid, [])
            if not outs:
                reconcile.append(f"missing {tid}")
            elif len(outs) > 1:
                reconcile.append(f"repeated {len(outs)} times {tid}")
            elif outs[0] != "ok":
                reconcile.append(f"not passed ({outs[0]}) {tid}")
        reconcile += [f"unexpected {tid}" for tid in got]

    def shown(text):   # change path: a child's own lines are indented, so only this runner's summary starts at column one
        return "\n".join("  " + line for line in text.splitlines()) if change else text

    for name, secs, output in failures:
        print(f"FAIL {name} ({secs:.1f}s)\n{shown(output)}")
    for name, rc, output, secs, _ in results:
        if rc:
            print(f"FAIL {name} (exit {rc}, {secs:.1f}s)\n{shown(output)}")
    for line in reconcile:
        print(line)
    # Per-suite counts, so a run on another machine can be compared with this one: a pass that skips tests is not the same check.
    # Per-test ids are summed under their suite directory.
    totals = {}
    for _, _, output, _, group in results:
        r, k = counts(output)
        if k and os.environ.get("CI_NIGHTLY_EVENTS"):
            for line in output.splitlines():
                if " ... skipped 'not run here," in line:
                    print(line)
        t = totals.setdefault(group, [0, 0])
        t[0] += r
        t[1] += k
    print("suite counts (ran, skipped):")
    for key in sorted(totals):
        print(f"  {key}: {totals[key][0]} ran, {totals[key][1]} skipped")
    if not change:   # full mode: every id run, so the lists of two runs can be compared (`grep "ids run"` over a run's Linux logs), then the identity of each skip that a job's event record reports (a job with no record shows only its count above)
        for name, _, output, _, _ in results:
            print(f"ids run {name}: {' '.join(ids_run(output, planned.get(name, ())))}")
        for spec in sorted(events_by_spec):
            for tid, outcome in events_by_spec[spec]:
                if outcome == "skip":
                    print(f"skipped {tid}")
    for d in split_groups:
        if d in spans:
            ran, skipped = totals[d]
            print(f"{d}: elapsed {spans[d][1] - spans[d][0]:.1f}s from its first part to its last ({len(split_groups[d])} parts, in the suite pool); "
                  f"tests {ran}, skips {skipped}")
    for d in measured:   # the measured suite's own time, whatever its place in the pool: its first file's start to its last file's end
        if d in spans:
            ran, skipped = totals[d]
            files_n = len({s.split("#", 1)[0] for s in measured[d]})   # files, and the jobs they were cut into (a CLASS_SPLIT file is one job per class group)
            print(f"{d}: elapsed {spans[d][1] - spans[d][0]:.1f}s from its first file to its last ({files_n} files, {len(measured[d])} jobs, heaviest first, in the suite pool); "
                  f"tests {ran}, skips {skipped}")
    failed = len(failures) + sum(1 for _, rc, _, _, _ in results if rc) + (1 if reconcile else 0)
    serial = sum(r[3] for r in results)
    slowest = sorted(results, key=lambda r: r[3], reverse=True)[:3]
    print(f"ci-par: {n_suites} suites ({SUITE_PROCESSES} at a time), {test_count} per-test ids ({TEST_PROCESSES} at a time), "
          f"wall {wall:.1f}s, serial sum {serial:.0f}s, {failed} failed")
    for job, secs, holders in HELD:
        print(f"HELD {job}: its output pipe stayed open {secs:.1f}s after it exited, held by: " + ("; ".join(holders) or "none found"))
    print("slowest: " + ", ".join(f"{name} {secs:.0f}s" for name, _, _, secs, _ in slowest))
    for line in format_task_timings(results, wall):
        print(line)
    for path in full_idfiles.values():
        os.unlink(path)
    if full_idir:
        os.rmdir(full_idir)
    if args.folder:
        ran, skipped = totals.get(args.folder[0], (0, 0))
        print(f"Ran {ran} tests in {wall:.3f}s")
        print(("FAILED" if failed else "OK") + f" (skipped={skipped})")
    if change:
        for spec in change_idfiles.values():
            os.unlink(spec)
        os.rmdir(change_idir)
        if failed:
            print(f"FAILED (change path: {len(reconcile)} id problem(s) and {failed - (1 if reconcile else 0)} other failure(s), listed above)")
        else:
            print(f"Ran {len(want)} tests in {wall:.3f}s")
            print("OK (skipped=0)")
    sys.stdout.flush()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
