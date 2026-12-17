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
--change-path DIR  run the workflow suite alone with public fixtures and exclude the live notice.
--change-shard 1/2|2/2 tests/t3-workflows  one half of the workflow suite for a two-pod change check; one half alone never passes the suite.
SUITE[:PATTERN]  `python3 -m unittest discover -s SUITE [-p PATTERN] -v`, one per CPU at a time, run from the current directory (the repo
                 root in CI). Each suite gets its own process, forked from one that has started Python and imported unittest
                 (scripts/ci-par-suites.py), so the interpreter start is paid once, not once per suite.
A SUITE with a MEASURED_SECONDS entry (tests/t3-workflows) runs as one job per test*.py file, `SUITE:FILE` (a CLASS_SPLIT file: one job per group of its classes, `SUITE:FILE#A+B`), heaviest first, in that same
suite pool: its files share the pool's CPUs, and no second pool starts. Its counts are summed under the directory, and it prints its elapsed
time from its first file to its last. A file its listing finds and no job runs, a spec named twice, or a file that runs a different number of
tests from its listing fails the run. A class or module setup skip leaves its tests unrun and fails that check.

Both pools run at once. Prints the wall time and, for each failure, its name and its full output.
Exits 1 if anything fails, including a per-test directory whose tests cannot be listed or are empty.
"""
import argparse
import calendar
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


# Sum of case durations in the four-CPU run at 6a5ef6a99, with the measured plane-sync scenario replacing the old one in stewards.
# These weights set only the order. Every test file runs, including new ones, which get the mean weight.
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


# Per-class case seconds for the two CLASS_SPLIT files, from the four-CPU step-a receipt (721279c2d207, kgate job 20261214T195647Z-3a844a; the
# sum of each class's case durations). These weights set the order of the class jobs and how their classes are packed into groups (change_path_jobs). A class it does not list counts as the mean of those it lists.
MEASURED_CLASS_SECONDS = {
    "test_t3_workflows.T3WorkflowsTests": 130.524,
    "test_vouch_workflow.VouchSecondRead": 73.773,
    "test_vouch_workflow.VouchFast": 52.285,
    "test_vouch_workflow.VouchScopedRepair": 39.948,
    "test_vouch_workflow.VouchConverges": 28.863,
    "test_t3_workflows.ChangeAdoptTests": 23.805,
    "test_vouch_workflow.VouchWorkflow": 14.515,
    "test_t3_workflows.ChangeDispatchProofTest": 13.636,
    "test_t3_workflows.ChangeOwnerGapsTests": 12.999,
    "test_t3_workflows.SuiteReceiptTests": 9.679,
    "test_t3_workflows.ChangeRepairNoteTests": 6.817,
    "test_vouch_workflow.VouchHarnessMatrixTest": 2.096,
    "test_vouch_workflow.VouchProjectCheck": 0.624,
    "test_vouch_workflow.VouchRecordedRepair": 0.002,  # skipped in step-a (no recorded inputs there); the public fixtures now run it
}


# The change path (scripts/ci-suite tests/t3-workflows, decision #5996): the one live opt-in notice is left out, and the six recorded-input Vouch
# tests run on the labelled public fixtures under FIXTURE_ROOT. Nothing else is selected differently.
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURE_ROOT = os.path.join(REPO, "tests", "t3-workflows", "fixtures", "vouch-public")
EXCLUDED_LIVE = "test_vouch_workflow.VouchConverges.test_live_a_non_converging_stop_sends_a_real_notice_to_the_coordinator_thread"
PUBLIC_FIXTURE_IDS = (
    "test_vouch_workflow.VouchConverges.test_the_recorded_ci_speed_and_pr_triage_reports_through_the_workflow",
    "test_vouch_workflow.VouchRecordedRepair.test_a_the_recorded_pr_triage_precision_and_facts_reports_apply_three_send_facts_two_and_skip_the_conflict_loser",
    "test_vouch_workflow.VouchRecordedRepair.test_a_the_recorded_pr_triage_precision_report_is_applied_by_code_on_line_59_and_no_repairer_starts",
    "test_vouch_workflow.VouchRecordedRepair.test_b_the_recorded_pr_triage_recall_report_reaches_the_repairer_with_its_words_and_code_applies_nothing",
    "test_vouch_workflow.VouchRecordedRepair.test_c_the_recorded_requirements_round_puts_back_an_edit_on_an_uncited_line",
    "test_vouch_workflow.VouchRecordedRepair.test_the_recorded_requirements_round_applies_nine_by_code_sends_seven_and_lists_five_recall_items_with_no_anchor",
)


CLASS_SPLIT = ("test_vouch_workflow.py", "test_t3_workflows.py")   # each of these files runs as one job per group of its classes (change_path_jobs): one job per group, packed first-fit so no group's table weight exceeds the heaviest class weight; classes keep their listing order; each group's process pays its cold setup once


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


def change_path_jobs(d, files):
    """The change path's jobs, heaviest first: one per file, or for a CLASS_SPLIT file one per group of its classes, SUITE:FILE#A+B. The classes are
    packed by pack_class_groups under the heaviest class weight, and each group keeps its classes in listing order, so the group's one process pays
    the cold setup once. A file job weighs MEASURED_SECONDS, a group the sum of its MEASURED_CLASS_SECONDS (unlisted: the mean of its table).
    Returns {SUITE:FILE or SUITE:FILE#A+B: [ids]}; every listed id is in exactly one job."""
    seconds = MEASURED_SECONDS[d]
    mean = sum(seconds.values()) / len(seconds)
    class_mean = sum(MEASURED_CLASS_SECONDS.values()) / len(MEASURED_CLASS_SECONDS)
    cap = max(MEASURED_CLASS_SECONDS.values())
    weighed = []   # (weight, name, ids)
    for spec in module_specs(d):
        f = spec.split(":", 1)[1]
        ids = files.get(f, [])
        if f not in CLASS_SPLIT:
            weighed.append((seconds.get(f, mean), spec, ids))
            continue
        owners = {}   # class -> its ids; the classes are in listing order, as discover lists them
        for t in ids:
            owners.setdefault(t.rsplit(".", 1)[0], []).append(t)
        names = list(owners)
        cls_weight = [MEASURED_CLASS_SECONDS.get(c, class_mean) for c in names]
        for members in pack_class_groups([(w, n) for n, w in enumerate(cls_weight)], cap):
            group = [names[n] for n in members]
            label = "+".join(c.split(".", 1)[-1] for c in group)
            weighed.append((sum(cls_weight[n] for n in members), f"{spec}#{label}", [t for c in group for t in owners[c]]))
    return {name: ids for _, name, ids in sorted(weighed, key=lambda w: (-w[0], w[1]))}


def _public_fixture_env():
    """The public-fixture environment: clear the VOUCH_* environment, then point the Vouch tests at the labelled public fixtures under FIXTURE_ROOT.
    Children inherit it, so it must be set before discovery and before any job runs."""
    for k in [k for k in os.environ if k.startswith("VOUCH_")]:
        del os.environ[k]
    os.environ["VOUCH_FIXTURE_PUBLIC"] = "1"
    os.environ["VOUCH_RECORDED_ROOT"] = FIXTURE_ROOT


def change_path_listing(d):
    """Before anything runs: clear the VOUCH_* environment, set the public-fixture environment, list every id in d, and leave out the one live
    opt-in notice (it must be found exactly once). Returns ({FILE: ids}, {SUITE:FILE: idfile}) with one id file for each test*.py in d, empty or not."""
    _public_fixture_env()
    files = module_ids(d)
    if sum(ids.count(EXCLUDED_LIVE) for ids in files.values()) != 1:
        raise RuntimeError(f"the excluded live notice must be found exactly once in {d}")
    for ids in files.values():
        if EXCLUDED_LIVE in ids:
            ids.remove(EXCLUDED_LIVE)
    missing = [t for t in PUBLIC_FIXTURE_IDS if not any(t in ids for ids in files.values())]
    if missing:
        raise RuntimeError(f"the public fixture ids are not in the listing: {missing}")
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


# AGENT-323: tests/t3-workflows runs in two shards, one per standard Linux runner (ci.yml job tests, matrix shard 1/2 and 2/2). Leg 1 runs shard 1 first,
# then the rest of the Linux pool; leg 2 runs shard 2 and stops. Each shard runs its own jobs through scripts/ci-par-suites.py's one packed pool.
SHARD_DIR = "tests/t3-workflows"
SHARD_CRASH_JOB = "tests/t3-workflows:test_t3_workflows_gate_and_watchdog.py#crash"
CRASH_ID = "test_t3_workflows_gate_and_watchdog.T3WorkflowsTests.test_watchdog_is_crash_aware_logs_every_scan_first_and_triages_only_on_candidates"
CRASH_SECONDS = 71.405
SHARD_GROUPS = 4
EXPECTED_SKIPS = frozenset((EXCLUDED_LIVE, *PUBLIC_FIXTURE_IDS))
# The names only the two ci-par calls in scripts/ci-linux.sh and the budget job read. main() pops them all before any child starts.
SHARD_ENV = ("CI_WORKFLOW_SHARD", "CI_WORKFLOW_SHARD_FILE", "CI_LEG_START_FILE", "CI_MARKER_FILE", "CI_ARTIFACTS_FILE", "CI_RECONCILE_SHARDS",
             "CI_SHARD_EVIDENCE_1", "CI_SHARD_EVIDENCE_2", "TESTS_RESULT")
# The artifact clock (AGENT-323). A leg's marker is one tiny artifact uploaded just before its shard, bracketed by two monotonic readings (ci.yml).
# Its created_at (GitHub, whole UTC seconds) is the common reference. A runner's monotonic clock may run off the true rate by DRIFT (1000 ppm).
DRIFT = 0.001
MARKER_MAX_SECONDS = 60   # the upload step's bracket (a second upload or a stall): longer than this, the reading is unreliable


class ShardFail(Exception):
    """A reason the shard run or the budget fails. Its text is the FAIL line."""


def _read_marker(env):
    """The marker record ci.yml wrote for this leg (CI_MARKER_FILE), exactly as read: a dict, or None when the file is missing, unreadable or not an
    object. Never raises. The shard does not judge it, and it does not change the shard's pass or fail; the budget judges it (_marker_clock)."""
    try:
        with open(env["CI_MARKER_FILE"], encoding="utf-8") as fh:
            marker = json.load(fh)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return marker if isinstance(marker, dict) else None


def _load_artifacts(env):
    """The run's artifact listing (CI_ARTIFACTS_FILE, one JSON object a line, written by ci.yml's budget job): (rows, problems). Never raises. A file that is
    missing, unreadable or empty, or a line that is not a JSON object, is a problem, and rows is None. ci.yml moves the listing into place only when
    the whole listing was read, so a failed or partial listing leaves no file here."""
    try:
        with open(env.get("CI_ARTIFACTS_FILE") or "", encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except (OSError, ValueError):
        return None, ["missing, unreadable or incomplete"]
    rows = []
    for i, line in enumerate(lines, 1):
        try:
            row = json.loads(line)
        except ValueError:
            return None, [f"line {i} is not JSON"]
        if not isinstance(row, dict):
            return None, [f"line {i} is not an object"]
        rows.append(row)
    if not rows:
        return None, ["empty"]
    return rows, []


def shard_jobs(files):
    """{job name: (weight, [ids])} for every id of tests/t3-workflows, each id in exactly one job. The crash case is a job alone. The non-crash methods of
    the two T3WorkflowsTests classes split round-robin into SHARD_GROUPS jobs each (listing order); every other class is one job,
    test_obligation_gate_journey.py alternates its discovery-ordered ids across up to two nonempty jobs (#1, #2) each weighted at the unlisted-file mean,
    test_merge_gate_public_patch.py uses its sharded 2.790 s weight after that unlisted-file mean is computed, and every other file is one job."""
    seconds = MEASURED_SECONDS[SHARD_DIR]
    mean = sum(seconds.values()) / len(seconds)
    shard_seconds = {**seconds, "test_merge_gate_public_patch.py": 2.790}
    class_mean = sum(MEASURED_CLASS_SECONDS.values()) / len(MEASURED_CLASS_SECONDS)
    jobs = {SHARD_CRASH_JOB: (CRASH_SECONDS, [CRASH_ID])}
    for f in sorted(files):
        ids = [t for t in files[f] if t != CRASH_ID]
        if f == "test_obligation_gate_journey.py":
            for k in range(2):
                part = ids[k::2]
                if part:
                    jobs[f"{SHARD_DIR}:{f}#{k + 1}"] = (mean, part)
            continue
        classes = {}
        for t in ids:
            classes.setdefault(t.rsplit(".", 1)[0], []).append(t)
        split_file = f == "test_t3_workflows_gate_and_watchdog.py"
        if not split_file and f not in ("test_t3_workflows.py", "test_vouch_workflow.py"):
            jobs[f"{SHARD_DIR}:{f}"] = (shard_seconds.get(f, mean), ids)
            continue
        per_method = (seconds[f] - CRASH_SECONDS) / len(ids) if split_file else None   # the file's weight less the crash case, spread evenly
        for cls, members in classes.items():
            short = cls.split(".", 1)[1]
            if split_file or cls == "test_t3_workflows.T3WorkflowsTests":
                w = per_method if split_file else MEASURED_CLASS_SECONDS[cls] / len(members)
                for k in range(SHARD_GROUPS):
                    part = members[k::SHARD_GROUPS]
                    if part:
                        jobs[f"{SHARD_DIR}:{f}#{short}/{k + 1}"] = (w * len(part), part)
            else:
                jobs[f"{SHARD_DIR}:{f}#{short}"] = (MEASURED_CLASS_SECONDS.get(cls, class_mean), members)
    return jobs


def shard_assign(jobs):
    """({job name: shard 1 or 2}, {shard: [job names in launch order]}). The crash job is pinned to shard 2 and launches first there. The other jobs are
    dealt longest first into the lighter shard, a tie going to shard 1. Each shard then launches its jobs by descending weight, ties by name."""
    where = {SHARD_CRASH_JOB: 2}
    load = {1: 0.0, 2: jobs[SHARD_CRASH_JOB][0]}
    for name in sorted(jobs, key=lambda n: (-jobs[n][0], n)):
        if name in where:
            continue
        where[name] = 2 if load[2] < load[1] else 1
        load[where[name]] += jobs[name][0]
    order = {}
    for s in (1, 2):
        names = sorted((n for n in jobs if where[n] == s and n != SHARD_CRASH_JOB), key=lambda n: (-jobs[n][0], n))
        order[s] = [SHARD_CRASH_JOB] + names if s == 2 else names
    return where, order


def write_json(path, data):
    """Write data as JSON to path atomically: a temporary file beside it, then renamed onto it."""
    with tempfile.NamedTemporaryFile("w", dir=os.path.dirname(os.path.abspath(path)), delete=False, suffix=".tmp", encoding="utf-8") as handle:
        json.dump(data, handle)
        tmp_path = handle.name
    os.replace(tmp_path, path)


def run_shard(shard, env):
    """The shard run (ci.yml, shard 1/2 or 2/2, no suite named): this shard's jobs of tests/t3-workflows through the packed pool, then the evidence
    file (CI_WORKFLOW_SHARD_FILE). It always writes the file, with failed true when anything is missing or wrong. Returns 0 only when the shard passed."""
    if shard not in ("1/2", "2/2") or not env["CI_WORKFLOW_SHARD_FILE"]:
        print(f"FAILED (shard {shard!r}: needs 1/2 or 2/2 and CI_WORKFLOW_SHARD_FILE)")
        return 1
    n = int(shard[0])
    ev = {"shard": n, "of": 2, "run_id": os.environ.get("GITHUB_RUN_ID", ""), "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT", ""),
          "sha": os.environ.get("GITHUB_SHA", ""), "slots": 0, "discovered": [], "assigned": [], "launch_order": [], "executed": [],
          "leg_start_mono": None, "first_mono": None, "last_mono": None, "mono_seconds": None, "leg_seconds": None,
          "marker": None, "jobs": [], "longest": [], "failed_jobs": [], "failed": True}
    ok = False
    try:
        ok = _shard_body(n, env, ev)
    except Exception as e:   # recorded in the evidence (failed stays true); the run exits 1
        print(f"ci-par shard {shard}: {type(e).__name__}: {e}")
    finally:
        ev["failed"] = not ok
        write_json(env["CI_WORKFLOW_SHARD_FILE"], ev)
    print(f"ci-par shard {shard}: {len(ev['executed'])} ids executed, {len(ev['assigned'])} assigned, "
          f"first to last {ev['mono_seconds']!r} s, leg {ev['leg_seconds']!r} s, {'ok' if ok else 'FAILED'}")
    return 0 if ok else 1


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


def _shard_body(n, env, ev):
    """Fills ev and returns True when this shard's run passed on every check it makes itself (the budget reconciles the two shards)."""
    ev["marker"] = _read_marker(env)   # recorded as read; the budget judges it, and a bad marker never fails this shard
    files = module_ids(SHARD_DIR)
    ev["discovered"] = sorted(t for ids in files.values() for t in ids)
    if sum(ids.count(CRASH_ID) for ids in files.values()) != 1:
        raise ShardFail("the crash case is not listed exactly once")
    jobs = shard_jobs(files)
    where, order = shard_assign(jobs)
    names = order[n]
    ev["assigned"] = sorted(t for name in jobs if where[name] == n for t in jobs[name][1])
    ev["launch_order"] = names
    ev["slots"] = min(4, available_cpus())
    rc, text = _run_packed(names, {name: jobs[name][1] for name in names}, ev["slots"])
    ok = rc == 0
    try:
        records = json.loads(text)
        by_name = {r["suite"]: r for r in records}
    except (ValueError, TypeError, KeyError):
        print(text)   # the pool's own output: the failure is in it
        return False   # no record list: nothing is invented, the evidence keeps only what is known
    for name in names:
        r = by_name.get(name)
        if r is None:
            ok = False
            ev["failed_jobs"].append(name)
            print(f"FAIL {name}: the pool gave no record for it")
            continue
        events = r.get("events", [])
        ev["executed"] += events
        ev["jobs"].append({"name": name, "weight": jobs[name][0], "seconds": r["secs"], "cpu": r["cpu"]})
        if r["rc"] or sorted(e[0] for e in events) != sorted(jobs[name][1]):
            ok = False
            ev["failed_jobs"].append(name)
            print(f"FAIL {name} (exit {r['rc']}, {r['secs']:.1f}s, {len(events)} of {len(jobs[name][1])} ids reported)\n{r['out']}")
    ev["longest"] = [j["name"] for j in sorted(ev["jobs"], key=lambda j: -j["seconds"])[:5]]
    starts = [r["start"] for r in records if r["suite"] in names]
    ends = [r["end"] for r in records if r["suite"] in names]
    if starts and ends:
        ev["first_mono"], ev["last_mono"] = min(starts), max(ends)
        ev["mono_seconds"] = ev["last_mono"] - ev["first_mono"]
    try:   # the first setup step's time, written by ci.yml on the same machine's monotonic clock
        with open(env["CI_LEG_START_FILE"], encoding="utf-8") as fh:
            leg = float(fh.read().strip())
    except (OSError, ValueError, KeyError, TypeError):
        leg = None
    if leg is not None and math.isfinite(leg) and ev["first_mono"] is not None and leg <= ev["first_mono"]:
        ev["leg_start_mono"] = leg
        ev["leg_seconds"] = ev["last_mono"] - leg
    else:
        ok = False   # no usable leg start: the leg's time is unknown, so the shard fails
    return ok and ev["leg_seconds"] is not None


def _need(ev, key, kinds):
    v = ev.get(key)
    if type(v) not in kinds:
        raise ShardFail(f"evidence key {key} is missing or malformed")
    return v


def _strs(ev, key):
    """A non-empty list of distinct, non-empty strings under key (test ids or job names); ShardFail otherwise."""
    v = _need(ev, key, (list,))
    if not v or len(set(v)) != len(v) or any(type(t) is not str or not t for t in v):
        raise ShardFail(f"evidence list {key} is empty, duplicated or malformed")
    return v


def _load_evidence(env):
    """Both shards' evidence files as far as they can be read: ({shard: dict}, [problems]). Never raises. A file that is missing, not JSON, not an object or
    written for the other shard is a problem, and that shard is left out."""
    evs, problems = {}, []
    for n, key in ((1, "CI_SHARD_EVIDENCE_1"), (2, "CI_SHARD_EVIDENCE_2")):
        try:
            with open(env[key], encoding="utf-8") as fh:
                ev = json.load(fh)
        except (OSError, ValueError, KeyError, TypeError) as e:
            problems.append(f"shard {n} evidence missing or malformed ({e})")
            continue
        if not isinstance(ev, dict) or ev.get("shard") != n or type(ev.get("shard")) is not int:
            problems.append(f"shard {n} evidence is for another shard")
            continue
        evs[n] = ev
    return evs, problems


def _shown(v):
    """A number as the report shows it, or 'not recorded' when it is missing or not a finite number."""
    return repr(v) if type(v) in (int, float) and math.isfinite(v) else "not recorded"


def _failed_names(evs):
    """The jobs each shard's own evidence names as failed, as 'shard N: job' (only non-empty strings are shown)."""
    names = []
    for n in sorted(evs):
        failed = evs[n].get("failed_jobs")
        for name in failed if type(failed) is list else []:
            if type(name) is str and name:
                names.append(f"shard {n}: {name}")
    return names


def _describe(evs):
    """What each shard's evidence shows, whatever else failed: its status, slots, tests run and outcomes, its seconds, and the jobs it names as failed.
    A missing or malformed value shows as 'not recorded'; nothing is filled in. Never raises."""
    lines = []
    for n in sorted(evs):
        ev = evs[n]
        failed = ev.get("failed")
        status = "failed" if failed is True else "passed" if failed is False else "status not recorded"
        executed = ev.get("executed")
        if type(executed) is list and all(type(p) is list and len(p) == 2 for p in executed):
            counts = f"{len(executed)} tests run (ok {sum(p[1] == 'ok' for p in executed)}, skipped {sum(p[1] == 'skip' for p in executed)})"
        else:
            counts = "tests run not recorded"
        lines.append(f"shard {n}: {status}, slots {_shown(ev.get('slots'))}, {counts}, "
                     f"shard seconds {_shown(ev.get('mono_seconds'))}, leg seconds {_shown(ev.get('leg_seconds'))}")
    named = _failed_names(evs)
    lines.append("failed jobs: " + ("; ".join(named) if named else "none named in the evidence"))
    return lines


def _marker_clock(n, ev, rows):
    """Shard n's clock from its marker artifact, shared by the budget and its report. The marker is artifact workflow-shard-<n>-marker-attempt-<attempt>,
    uploaded just before the shard. In the run's listing (rows) exactly one row must have that name, and it must be this artifact id, unexpired, from this
    run and this commit. Its monotonic readings, b before the upload and a after it, bracket the artifact's created_at C, a whole UTC second from GitHub's
    artifact service. The true creation time lies in [C - 1, C + 1] (rounding not stated), and it happened at some monotonic time in [b, a]. So the offset
    k (UTC = monotonic + k) lies in [lo, hi] = [C - 1 - a, C + 1 - b]. Raises ShardFail with the reason; it never guesses. Returns (lo, hi, text)."""
    marker = ev.get("marker")
    if type(marker) is not dict:
        raise ShardFail(f"shard {n} has no marker record")
    attempt, run_id, sha = os.environ.get("GITHUB_RUN_ATTEMPT", ""), os.environ.get("GITHUB_RUN_ID", ""), os.environ.get("GITHUB_SHA", "")
    expected = f"workflow-shard-{n}-marker-attempt-{attempt}"
    if marker.get("name") != expected:
        raise ShardFail(f"shard {n} marker is not named {expected}")
    artifact_id = marker.get("artifact_id")
    if type(artifact_id) is not int or artifact_id <= 0:
        raise ShardFail(f"shard {n} marker has no artifact id")
    before, after = marker.get("before_mono"), marker.get("after_mono")
    if type(before) is not float or type(after) is not float or not (math.isfinite(before) and math.isfinite(after)):
        raise ShardFail(f"shard {n} marker has a missing or non-finite monotonic reading")
    if not before <= after or after - before > MARKER_MAX_SECONDS:
        raise ShardFail(f"shard {n} marker's upload bracket is reversed or over {MARKER_MAX_SECONDS} s")
    first, last = _need(ev, "first_mono", (float,)), _need(ev, "last_mono", (float,))
    if not (math.isfinite(first) and math.isfinite(last)) or not after <= first <= last:
        raise ShardFail(f"shard {n}: its marker is not before its first start, or its times are missing or reversed")
    if not isinstance(rows, list):
        raise ShardFail("artifact listing unavailable")
    named = [r for r in rows if isinstance(r, dict) and r.get("name") == expected]
    if not named:
        raise ShardFail(f"shard {n} marker {expected} is missing from the run's artifacts")
    if len(named) > 1:
        raise ShardFail(f"shard {n} marker name {expected} is on {len(named)} artifacts (conflicting)")
    row = named[0]
    wr = row.get("workflow_run")
    if row.get("id") != artifact_id or row.get("expired") is not False:
        raise ShardFail(f"shard {n} marker artifact {artifact_id} does not match the listing, or has expired")
    if type(wr) is not dict or type(wr.get("id")) is not int or str(wr["id"]) != run_id or wr.get("head_sha") != sha:
        raise ShardFail(f"shard {n} marker is from another run or commit (stale)")
    created = row.get("created_at")
    if type(created) is not str or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", created):
        raise ShardFail(f"shard {n} marker created_at is missing or malformed")
    try:
        c = calendar.timegm(time.strptime(created, "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
        raise ShardFail(f"shard {n} marker created_at is not a date")
    lo, hi = c - 1 - after, c + 1 - before
    text = (f"marker {expected} created_at {created} (epoch {c}), upload bracket {after - before!r} s, "
            f"clock offset [{lo!r}, {hi!r}), first start {first - after!r} s after the marker")
    return lo, hi, text


def _span(evs, bounds):
    """The budget's span across both shards on one reference, in seconds: (span, span_hi, skew). bounds[n] = (lo, hi, b) from _marker_clock, where b is
    the marker's reading before its upload. The raw span runs from the earliest start to the latest finish at the mid offset:
    max(last + mid) - min(first + mid), mid = (lo + hi) / 2. The worst case widens each end by its offset bound and by the drift since the marker:
    max(last + hi + DRIFT * (last - b)) - min(first + lo - DRIFT * (first - b)). It is one span from the earliest start to the latest finish, never a
    sum or a max of separate durations. skew is the setup skew |first_1 + mid_1 - (first_2 + mid_2)|. It reads only what _marker_clock checked."""
    mid = {n: (bounds[n][0] + bounds[n][1]) / 2 for n in bounds}
    start_mid = {n: evs[n]["first_mono"] + mid[n] for n in bounds}
    end_mid = {n: evs[n]["last_mono"] + mid[n] for n in bounds}
    span = max(end_mid.values()) - min(start_mid.values())
    end_hi = {n: evs[n]["last_mono"] + bounds[n][1] + DRIFT * (evs[n]["last_mono"] - bounds[n][2]) for n in bounds}
    start_lo = {n: evs[n]["first_mono"] + bounds[n][0] - DRIFT * (evs[n]["first_mono"] - bounds[n][2]) for n in bounds}
    span_hi = max(end_hi.values()) - min(start_lo.values())
    return span, span_hi, abs(start_mid[1] - start_mid[2])


def _clock_report(evs, rows, artifact_problems):
    """The clock lines for a failed budget's report, from the same _marker_clock and _span the budget uses: each shard's marker clock, and the raw span,
    worst case and setup skew when both shards check out. Never raises: a shard whose clock cannot be read is named as not checked, with why."""
    if artifact_problems:
        return [f"shard {n} clock: not checked (artifact listing: {'; '.join(artifact_problems)})" for n in sorted(evs)]
    lines, bounds = [], {}
    for n in sorted(evs):
        try:
            lo, hi, text = _marker_clock(n, evs[n], rows)
        except Exception as e:
            lines.append(f"shard {n} clock: not checked ({e})")
            continue
        lines.append(f"shard {n} clock: {text}")
        bounds[n] = (lo, hi, evs[n]["marker"]["before_mono"])
    if sorted(bounds) == [1, 2]:
        try:
            span, span_hi, skew = _span(evs, bounds)
            lines.insert(0, f"raw span {span!r} s, worst case {span_hi!r} s, setup skew {skew!r} s")
        except Exception as e:
            lines.append(f"raw span not computed ({e})")
    return lines


def _reconcile(env, report, evs, reached, rows, artifact_problems):
    """The budget's checks. evs is filled with each shard's evidence as far as it can be read, so reconcile_shards can show it when a check fails.
    reached is set once the checks reach the clock, so reconcile_shards does not print the clock lines twice. rows and artifact_problems come from
    _load_artifacts. Raises ShardFail with the reason on the first failed check; appends the measurements to report on the way."""
    loaded, problems = _load_evidence(env)
    evs.update(loaded)
    if env["TESTS_RESULT"] != "success":   # a red tests job stays a failure; reconcile_shards shows the evidence with it
        raise ShardFail(f"tests {env['TESTS_RESULT'] or 'missing'}")
    if problems:
        raise ShardFail("; ".join(problems))
    run_id, attempt, sha = os.environ.get("GITHUB_RUN_ID", ""), os.environ.get("GITHUB_RUN_ATTEMPT", ""), os.environ.get("GITHUB_SHA", "")
    if not (run_id and attempt and sha):
        raise ShardFail("no run id, run attempt or sha")
    for n, ev in evs.items():
        if type(ev.get("of")) is not int or ev["of"] != 2 or ev.get("run_id") != run_id or ev.get("run_attempt") != attempt or ev.get("sha") != sha:
            raise ShardFail(f"shard {n} evidence is from another run, attempt or commit")
        if ev.get("failed") is not False:
            raise ShardFail(f"shard {n} did not pass")
    discovered = _strs(evs[1], "discovered")
    if _strs(evs[2], "discovered") != discovered:
        raise ShardFail("the two shards discovered different tests")
    assigned = {}
    for n, ev in evs.items():
        assigned[n] = set(_strs(ev, "assigned"))
        slots = _need(ev, "slots", (int,))
        if not 1 <= slots <= 4:
            raise ShardFail(f"shard {n} slot count {slots} is not in 1..4")
        _strs(ev, "launch_order")
    if assigned[1] & assigned[2] or assigned[1] | assigned[2] != set(discovered):
        raise ShardFail("the shards' assigned tests overlap or do not add up to the full listing")
    if CRASH_ID not in assigned[2] or CRASH_ID in assigned[1]:
        raise ShardFail("the crash case is not on shard 2 alone")
    if evs[2]["launch_order"][0] != SHARD_CRASH_JOB:
        raise ShardFail("shard 2 does not launch the crash case first")
    outcomes = []
    for n, ev in evs.items():
        executed = _need(ev, "executed", (list,))
        for pair in executed:
            if not (isinstance(pair, list) and len(pair) == 2 and type(pair[0]) is str and pair[0] and pair[1] in ("ok", "skip")):
                raise ShardFail(f"shard {n} has a malformed or unknown outcome: {pair!r}")
        if sorted(p[0] for p in executed) != sorted(assigned[n]):
            raise ShardFail(f"shard {n} did not run exactly its assigned tests, each once")
        outcomes += executed
    skips = {tid for tid, o in outcomes if o == "skip"}
    oks = sum(1 for _, o in outcomes if o == "ok")
    report.insert(0, f"discovered {len(discovered)}, ok {oks}, skipped {len(skips)}: {', '.join(sorted(skips))}")   # counts stay in the report on a failure
    if skips != set(EXPECTED_SKIPS):
        raise ShardFail(f"skipped tests are {sorted(skips)}, expected the seven known skips")
    if oks != len(discovered) - len(EXPECTED_SKIPS):
        raise ShardFail(f"{oks} passed, expected {len(discovered) - len(EXPECTED_SKIPS)}")
    # Each shard's clock is its marker artifact's created_at, bracketed by the marker's two monotonic readings (_marker_clock). A missing or bad
    # listing fails here, by name, before any shard's clock is read.
    bounds, first, last, cpu = {}, {}, {}, {}
    reached["clock"] = True
    if artifact_problems:
        raise ShardFail("artifact listing: " + "; ".join(artifact_problems))
    for n, ev in evs.items():
        lo, hi, clock_text = _marker_clock(n, ev, rows)
        bounds[n] = (lo, hi, ev["marker"]["before_mono"])
        first[n], last[n] = _need(ev, "first_mono", (float,)), _need(ev, "last_mono", (float,))
        mono = _need(ev, "mono_seconds", (float,))
        leg = _need(ev, "leg_seconds", (float,))
        leg_start = _need(ev, "leg_start_mono", (float,))
        if not all(math.isfinite(x) for x in (first[n], last[n], mono, leg, leg_start)) or last[n] < first[n] or mono <= 0 or leg <= 0:
            raise ShardFail(f"shard {n} has missing, non-finite or reversed times")
        if abs(mono - (last[n] - first[n])) > 1e-3 or leg_start > first[n] or abs(leg - (last[n] - leg_start)) > 1e-3 or leg < mono - 1e-3:
            raise ShardFail(f"shard {n}: its start, finish and leg durations are inconsistent")
        jobs = _need(ev, "jobs", (list,))
        for j in jobs:
            if type(j) is not dict or type(j.get("name")) is not str or not j["name"] or any(type(j.get(k)) not in (float, int) or not math.isfinite(j[k]) for k in ("weight", "seconds", "cpu")):
                raise ShardFail(f"shard {n} has a malformed job row")
        job_names = [j["name"] for j in jobs]
        if len(set(job_names)) != len(job_names) or sorted(job_names) != sorted(_strs(ev, "launch_order")):
            raise ShardFail(f"shard {n}: its job rows are not its launch order, each job once")
        longest = _strs(ev, "longest")
        if len(longest) != min(5, len(jobs)) or not set(longest) <= set(job_names):
            raise ShardFail(f"shard {n}: its longest-jobs list does not match its job rows")
        cpu[n] = sum(j["cpu"] for j in jobs)
        report.append(f"shard {n}: slots {ev['slots']}, {clock_text}, shard seconds {mono!r}, "
                      f"leg seconds {leg!r}, cpu {cpu[n]!r} s, launch order starts {evs[n]['launch_order'][0]}, "
                      f"longest {', '.join(longest)}")
    span, span_hi, skew = _span(evs, bounds)
    report.insert(0, f"raw span {span!r} s, worst case {span_hi!r} s, setup skew {skew!r} s")   # on a failure too
    if not (0 < span < 120):   # NaN and inf fail this comparison too
        raise ShardFail(f"span {span!r} s is not under 120 s")
    if not (0 < span_hi < 120):
        raise ShardFail(f"time not reliable enough to prove under 120 s (worst case {span_hi!r} s)")
    for n, ev in evs.items():
        if span < ev["mono_seconds"] - 1e-3:
            raise ShardFail(f"span {span!r} s is less than shard {n}'s own {ev['mono_seconds']!r} s")
    return f"span {span!r} s, worst case {span_hi!r} s (budget 120 s)"


def reconcile_shards(env):
    """ci.yml's budget job (CI_RECONCILE_SHARDS=1): the two shards' evidence reconciled against the full listing and timed across both machines.
    Prints one `ci-time-budget:` verdict and the measurements; returns 0 only on OK. Any missing, malformed or unreliable input is a FAIL."""
    report, evs, reached = [], {}, {}
    rows, artifact_problems = _load_artifacts(env)   # never raises; a problem is named where the clock is checked
    try:
        verdict = "OK - " + _reconcile(env, report, evs, reached, rows, artifact_problems)
        status = 0
    except Exception as e:   # fail closed: anything unexpected in the evidence is a FAIL, never a pass
        named = _failed_names(evs)
        verdict = f"FAIL - {e}" + (f" (failed jobs: {'; '.join(named)})" if named else "")
        # What the evidence shows, ahead of whatever the checks reached; a red tests job is shown the same way. The clock lines are added here only when
        # the checks did not reach the clock, since a later failure has already printed them.
        report[0:0] = _describe(evs) + ([] if reached else _clock_report(evs, rows, artifact_problems))
        status = 1
    line = "ci-time-budget: " + verdict
    print(line)
    for r in report:
        print(r)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            summary.write(line + "\n" + "".join(r + "\n" for r in report))
    return status


def shard_leg_problem(path):
    """Leg 1's check of its own shard run (the pool never runs the shard's suite again): None when shard 1 wrote a passing evidence file, else why not."""
    try:
        with open(path, encoding="utf-8") as fh:
            ev = json.load(fh)
    except (OSError, ValueError) as e:
        return f"the shard-1 evidence is unreadable ({e})"
    if not isinstance(ev, dict) or ev.get("shard") != 1 or ev.get("failed") is not False:
        failed = ev.get("failed_jobs", []) if isinstance(ev, dict) else []
        return "shard 1 did not pass: " + (", ".join(str(n) for n in failed) or "its evidence file says failed or is malformed")
    return None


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
    """One half of tests/t3-workflows for the two-pod change check (AGENT-323, decision #6158): leg n of 2, with the public fixtures and without the live
    notice. Its jobs are shard_jobs and shard_assign's leg n, run through the same packed pool as the GitHub shards, and every job's events are checked.
    On success it prints one CI-SHARD line, `Ran N tests in S s` and `OK (skipped=0)`, and nothing else at column one. One half alone never passes the suite."""
    start = time.monotonic()
    shard = f"{n}/2"
    detail = ""   # child output, shown indented under a failure
    try:
        _public_fixture_env()
        files = module_ids(SHARD_DIR)
        discovered = sorted(t for ids in files.values() for t in ids)
        if len(set(discovered)) != len(discovered):
            raise ShardFail("a test id is listed more than once")
        for tid in (CRASH_ID, EXCLUDED_LIVE):
            if discovered.count(tid) != 1:
                raise ShardFail(f"{tid} is not listed exactly once")
        absent = [t for t in PUBLIC_FIXTURE_IDS if t not in discovered]
        if absent:
            raise ShardFail(f"public fixture ids are not listed: {absent}")
        jobs = shard_jobs(files)
        _, order = shard_assign(jobs)   # assigned on the full listing, before the live notice is taken out
        if jobs[SHARD_CRASH_JOB][1] != [CRASH_ID] or order[2][0] != SHARD_CRASH_JOB:
            raise ShardFail("the crash case is not a job of its own, first on shard 2")
        names = order[n]
        assigned = sorted(t for name in names for t in jobs[name][1])
        ids_by_name = {}   # this leg's jobs without the live notice; a job the notice empties is not launched
        for name in names:
            kept = [t for t in jobs[name][1] if t != EXCLUDED_LIVE]
            if kept:
                ids_by_name[name] = kept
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
        if ran_ids != sorted(t for t in assigned if t != EXCLUDED_LIVE):
            raise ShardFail("the tests run are not this leg's assigned tests less the live notice, each once")
        excluded = [EXCLUDED_LIVE] if EXCLUDED_LIVE in assigned else []
        public = [t for t in ran_ids if t in PUBLIC_FIXTURE_IDS]
        wall = time.monotonic() - start
    except Exception as e:   # every failure is reported the same way; _run_packed has already removed its id files
        reason = str(e) if isinstance(e, ShardFail) else type(e).__name__
        if not isinstance(e, ShardFail):
            detail = str(e)
        if detail:
            print("\n".join("  " + line for line in detail.splitlines()))
        print(f"FAILED (change shard {shard}: {reason})")
        return 1
    line = {"shard": shard, "discovered": discovered, "assigned": assigned, "executed": executed, "excluded": excluded, "public": public}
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


def main():
    # Taken before any child starts, so no child (or nested ci-par run) inherits a shard name. Unsharded runs set none, so they pop nothing.
    shard_env = {k: os.environ.pop(k, "") for k in SHARD_ENV}
    if any(a.startswith("--change-shard") for a in sys.argv[1:]):   # the two-pod change check: exactly one of two argument lists, and no shard environment
        argv = sys.argv[1:]
        if argv not in (["--change-shard", "1/2", SHARD_DIR], ["--change-shard", "2/2", SHARD_DIR]) or any(shard_env.values()):
            print("FAILED (--change-shard takes exactly 1/2 or 2/2 and tests/t3-workflows, nothing else)")
            return 2
        return run_change_shard(int(argv[1][0]))
    if shard_env["CI_RECONCILE_SHARDS"] == "1":
        return reconcile_shards(shard_env)
    shard = shard_env["CI_WORKFLOW_SHARD"]
    if shard and len(sys.argv) == 1:   # ci.yml's shard run: no suite named
        return run_shard(shard, shard_env)
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--per-test", action="append", default=[], metavar="DIR")
    ap.add_argument("--split", nargs=2, action="append", default=[], metavar=("N", "DIR"))
    ap.add_argument("--shards", nargs=2, metavar=("N", "DIR"))
    ap.add_argument("--hold", action="append", default=[], metavar="ID")
    ap.add_argument("--hold-file", metavar="FILE")
    ap.add_argument("--change-path", action="append", metavar="DIR", help="run tests/t3-workflows alone with public fixtures")
    ap.add_argument("suites", nargs="*", metavar="SUITE[:PATTERN]")
    args = ap.parse_args()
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
    if args.shards and not (args.shards[0].isdigit() and int(args.shards[0]) > 0):
        ap.error("--shards N must be a positive integer")
    shard_problem = None
    if shard:   # leg 1's pool call (ci-linux.sh): tests/t3-workflows is not run here again, shard 1's evidence is checked instead
        if shard != "1/2" or change or not shard_env["CI_WORKFLOW_SHARD_FILE"] or SHARD_DIR not in args.suites:
            print(f"FAILED (shard {shard!r}: only leg 1 (1/2) runs the pool, and its suites must include {SHARD_DIR})")
            return 1
        args.suites = [s for s in args.suites if s != SHARD_DIR]
        shard_problem = shard_leg_problem(shard_env["CI_WORKFLOW_SHARD_FILE"])
        print(f"{SHARD_DIR}: shard 1 of 2 ran first in its own step; the pool runs the rest", flush=True)

    n_suites = len(args.suites)   # the suites named on the command line: a measured suite counts once, however many files it runs
    change_expect, change_idfiles, change_idir, change_spec_ids = {}, {}, None, {}
    if change:
        try:
            change_expect, change_idfiles, change_idir, change_spec_ids = change_path_listing(args.suites[0])
        except RuntimeError as e:
            print(f"FAILED (change path selection: {e})")
            return 1
        print(f"Excluded {EXCLUDED_LIVE}", flush=True)
        for tid in PUBLIC_FIXTURE_IDS:
            print(f"public-fixture {tid}", flush=True)
    change_d = args.suites[0] if change else None
    failures = []   # (name, secs, output) for work that never started
    if shard_problem:   # leg 1: shard 1 did not pass, so the workflow suite is a failure here too
        failures.append((SHARD_DIR, 0.0, shard_problem))
    full_expect, full_idfiles, full_idir, listed_failed = {}, {}, None, set()   # full mode: a measured suite's {FILE: ids} from one listing, and id files for its whole-class jobs
    measured = {}   # a measured suite's directory -> its SUITE:FILE specs, heaviest first
    expanded = []
    for spec in args.suites:
        if spec in MEASURED_SECONDS:
            if change:
                measured[spec] = list(change_idfiles)
            else:   # full mode: one listing, made before the jobs are cut (a whole-class job needs its ids); CLASS_SPLIT files run one job per class group, the others stay one job per file
                try:
                    full_expect[spec] = module_ids(spec)
                except RuntimeError as e:
                    failures.append((spec, 0.0, str(e)))
                    listed_failed.add(spec)
                    measured[spec] = module_specs(spec)
                else:
                    jobs = change_path_jobs(spec, full_expect[spec])
                    measured[spec] = list(jobs)
                    for name, job_ids in jobs.items():
                        if name.split(":", 1)[1].split("#")[0] in CLASS_SPLIT:
                            if not full_idir:
                                full_idir = os.path.join(os.environ.get("TMPDIR") or "/tmp", f"ci-par-ids-{os.getpid()}")
                                os.makedirs(full_idir, exist_ok=True)
                            path = os.path.join(full_idir, f"{len(full_idfiles)}.ids")
                            with open(path, "w", encoding="utf-8") as fh:
                                fh.write("".join(t + "\n" for t in job_ids))
                            full_idfiles[name] = path
                            change_spec_ids[name] = job_ids
            expanded += measured[spec]
        else:
            expanded.append(spec)
    args.suites = expanded
    group_of = {m: d for d, specs in measured.items() for m in specs}   # each file's spec -> its suite directory
    expect = {}   # a measured suite's directory -> {FILE: tests its listing finds}
    spans = {}   # a measured suite's directory -> (first file's start, last file's end), time.monotonic()
    test_count = 0
    start = time.monotonic()
    results = []   # (name, rc, output, secs)
    events_by_spec = {}   # a change-path spec -> [[id, outcome]] the child reported, one per id it ran
    with cf.ThreadPoolExecutor(TEST_PROCESSES) as tests_pool, cf.ThreadPoolExecutor(SUITE_PROCESSES) as suite_pool, cf.ThreadPoolExecutor(1) as suites_pool:
        pending = {}

        def submit(name, cmd, cwd, kind, group):
            pool = tests_pool if kind == "fork" else suites_pool if kind == "suites" else suite_pool
            fut = pool.submit(run, cmd, cwd or os.getcwd())
            pending[fut] = (name, group, kind)
            return fut

        if args.suites:   # one process forks each suite from an interpreter that has imported unittest (scripts/ci-par-suites.py), SUITE_PROCESSES at a time
            # started first: it needs no listing, so it runs while the directories below are listed
            packed = [f"--packed={d}" for d in measured]
            ids = [f"--ids={spec}={path}" for spec, path in {**change_idfiles, **full_idfiles}.items()]   # the change path runs each listed job's ids by name; full mode does so for its whole-class jobs
            submit("the suite pool", [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "ci-par-suites.py"), str(SUITE_PROCESSES), *packed, *ids, *args.suites],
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
        expect.update(change_expect)
        expect.update(full_expect)   # full mode's listing, made before the jobs were cut
        for d in measured:   # the listing each file's count is checked against (a directory whose listing failed was reported above)
            if d in expect or d in listed_failed:
                continue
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
                    if rc:
                        raise ValueError("suite runner failed")
                except ValueError:
                    failures += [(spec, secs, f"the suite runner gave no result (exit {rc}):\n{out}") for spec in args.suites]   # a FAIL line per suite, as the gate reads them
                else:
                    results += [(r["suite"], r["rc"], r["out"], r["secs"], group_of.get(r["suite"], r["suite"])) for r in records]
                    events_by_spec.update({r["suite"]: r["events"] for r in records if "events" in r})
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
    # record runs the tests the listing finds in its file.
    for d, specs in measured.items():
        if d in expect:
            run_files = {spec.split(":", 1)[1].split("#")[0] for spec in specs}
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
            ids = change_spec_ids[name] if name in change_spec_ids else expect[group].get(f, [])   # a whole-class job (either mode) has its own ids
            want, ran = len(ids), counts(output)[0]
            if ran != want:
                failures.append((name, secs, f"incomplete: ran {ran} tests, expected {want} in {f}"))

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
        t = totals.setdefault(group, [0, 0])
        t[0] += r
        t[1] += k
    print("suite counts (ran, skipped):")
    for key in sorted(totals):
        print(f"  {key}: {totals[key][0]} ran, {totals[key][1]} skipped")
    if not change:   # full mode: the identity of each skip that a job's event record reports (a job with no record shows only its count above)
        for spec in sorted(events_by_spec):
            for tid, outcome in events_by_spec[spec]:
                if outcome == "skip":
                    print(f"skipped {tid}")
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
