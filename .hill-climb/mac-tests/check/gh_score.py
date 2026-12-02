#!/usr/bin/env python3
"""Per-step check for the macOS mise-tests climb: run the real job on a GitHub macOS runner and print its wall-clock.

Takes the working tree as it is (tracked and untracked, not ignored), commits it to a private ref on a throwaway branch with every job in
.github/workflows/ci.yml except `mise-tests` (and `plan`, which it needs) switched off, pushes that branch, dispatches the workflow on it, waits for
the mise-tests job and prints, as the last lines:
    WORK ran=<tests run, all suites, plus the tests left to the Linux job with locked evidence (relock 24, linux_credit)>
    ERRORS n=<failed tests, plus 1 when the job did not end green>
    SCORE seconds=<mise-tests job, started_at to completed_at>
A 429 from a tool download is retried once and printed as FLAKE-429 (the failed attempt is not scored). No sleep loops: gh run watch does the waiting.
Never touches the climb branch or the working tree. Needs gh logged in and push access to origin.
"""
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

REPO = "cartwmic/dotfiles"
HOLDOUT_BRANCH = "mac-climb-holdout"
RUN_BRANCH = "mac-climb-run"
RUNS = 2   # relock 16: the count is the score and is the same on any VM, so two runs (their agreement is printed as SPREAD weight)
WAIT_FOR_RUNNER_S = 40 * 60   # relock 13: the score pairs inside one job, so a long queue costs time but not accuracy


def sh(*a, **kw):
    return subprocess.run(list(a), capture_output=True, text=True, **kw)


def root():
    return sh("git", "rev-parse", "--show-toplevel").stdout.strip()


def snapshot(rootdir, keep=("plan", "mise-tests"), extra_job=None, order="BSSB", marker=None):
    """A commit of the working tree on a private index, with the other jobs disabled. Returns the commit id."""
    idx = tempfile.mktemp(prefix="climbidx.")
    env = dict(os.environ, GIT_INDEX_FILE=idx)
    try:
        subprocess.run(["git", "read-tree", "HEAD"], cwd=rootdir, env=env, check=True)
        # Relock 26: -f only for the locked check files the job needs; the tree itself is added without -f, so what git ignores stays out.
        # With "." under -f every scored push carried the whole ignored .hill-climb folder (notes, log, 287 MB of traces and diag data) to the
        # public repo, and the step pools, which run in that checkout, paid for it: each test that copies the repo walked those 2,080 files, so
        # a relock read base against itself as 1.13 and 1.18 (relock 25).
        subprocess.run(["git", "add", "-A", "-f", "--", ".hill-climb/mac-tests/check", ".hill-climb/mac-tests/holdout/index.tsv", ".hill-climb/mac-tests/holdout/run.sh", ".hill-climb/mac-tests/holdout/*.patch"], cwd=rootdir, env=env, check=True)
        subprocess.run(["git", "add", "-A", "--", "."], cwd=rootdir, env=env, check=True)
        tree = subprocess.run(["git", "write-tree"], cwd=rootdir, env=env, capture_output=True, text=True, check=True).stdout.strip()
    finally:
        if os.path.exists(idx):
            os.unlink(idx)
    # Switch off every job but plan and mise-tests: drop the job's own one-line `if:` and put `if: false` first.
    ci = sh("git", "show", tree + ":.github/workflows/ci.yml", cwd=rootdir).stdout
    out, job, in_jobs = [], None, False
    for line in ci.split("\n"):
        if line == "jobs:":
            in_jobs = True
        m = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line) if in_jobs else None
        if m:
            job = m.group(1)
        off = in_jobs and job not in (None,) + tuple(keep)
        if off and re.match(r"^    if:", line):
            continue
        out.append(line)
        if m and off:
            out.append("    if: false")
    new = "\n".join(out)
    if "mise-tests" in keep:
        head = sh("git", "rev-parse", "HEAD", cwd=rootdir).stdout.strip()
        base_ci = sh("git", "show", "HEAD:.github/workflows/ci.yml", cwd=rootdir).stdout
        new = add_pairs(new, ci, base_ci, head, order)
        new = add_count(new)
    if extra_job:
        new = new.rstrip("\n") + "\n\n" + extra_job
    if marker:
        # Relock 39: the run's title carries a marker made for this dispatch, so one_attempt finds its own run by name (see there).
        assert new.startswith("name: CI\n"), "ci.yml no longer starts with its name"
        new = new.replace("name: CI\n", "name: CI\nrun-name: %s\n" % marker, 1)
    blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=rootdir, input=new, capture_output=True, text=True, check=True).stdout.strip()
    env = dict(os.environ, GIT_INDEX_FILE=tempfile.mktemp(prefix="climbidx."))
    try:
        subprocess.run(["git", "read-tree", tree], cwd=rootdir, env=env, check=True)
        subprocess.run(["git", "update-index", "--cacheinfo", "100644,%s,.github/workflows/ci.yml" % blob], cwd=rootdir, env=env, check=True)
        tree2 = subprocess.run(["git", "write-tree"], cwd=rootdir, env=env, capture_output=True, text=True, check=True).stdout.strip()
    finally:
        os.path.exists(env["GIT_INDEX_FILE"]) and os.unlink(env["GIT_INDEX_FILE"])
    head = sh("git", "rev-parse", "HEAD", cwd=rootdir).stdout.strip()
    c = subprocess.run(["git", "-c", "user.name=climb", "-c", "user.email=climb@example.com", "commit-tree", tree2, "-p", head, "-m", "mac climb check run"],
                       cwd=rootdir, capture_output=True, text=True, check=True).stdout.strip()
    return c


POOL_START = "      - name: macOS suites at once"
POOL_END = "      - name: work-profile scripts, golden effects"


def pool_step(ci):
    """The text of the pool step in a ci.yml (from its `- name:` to the next step)."""
    i = ci.index(POOL_START)
    step = ci[i:ci.index("\n      - ", i + 1) + 1]
    # comment lines at step level (6 spaces) just before the next step belong to that step, not to this one's run block (main's
    # golden step has such a preamble since #1280; carried into a pair step they ended its block scalar and broke the YAML)
    lines = step.rstrip("\n").split("\n")
    while lines and re.match(r"^      #", lines[-1]):
        lines.pop()
    return "\n".join(lines) + "\n"


def pair_step(ci, side, n, base_sha):
    """The pool step of one tree, renamed, run again with its output kept off the job log: it prints one line, PAIR <side> <n> cpu=<pool cpu-s>.
    side base runs in a worktree of the base commit (the snapshot's parent), side step in the checkout itself."""
    step = pool_step(ci)
    step = step.replace(POOL_START, "      - name: climb pair %s %d (not scored as tests; only its pool cpu)" % (side, n) + "\n        if: ${{ !cancelled() }}\n        #", 1)
    step = step.replace("${{ runner.temp }}/golden-effects", "${{ runner.temp }}/golden-pair-%s-%d" % (side, n))
    out = "$RUNNER_TEMP/pair-%s-%d.log" % (side, n)
    if side == "base":
        pre = ('[ -d "$RUNNER_TEMP/pair-base" ] || { git fetch -q --depth 1 origin %s && git worktree add -q --detach "$RUNNER_TEMP/pair-base" %s; }\n'
               '          cd "$RUNNER_TEMP/pair-base"\n          ' % (base_sha, base_sha))
    else:
        pre = ""
    a = "        run: |\n          scripts/mise-tests-par.py <<'EOF'\n"
    assert step.count(a) == 1, "pool step shape changed"
    step = step.replace(a, "        run: |\n          %sscripts/mise-tests-par.py > \"%s\" 2>&1 <<'EOF' || true\n" % (pre, out))
    # per command its cpu (PAIRCMD), then one line: the pool's cpu, the tests it ran and how many failed (a pair pool that crashed or
    # skipped tests must not read as cheap). The summariser is the check's own file, in this checkout whichever side ran.
    step = step.rstrip("\n") + "\n" + '          python3 "$GITHUB_WORKSPACE/.hill-climb/mac-tests/check/pairsum.py" %s %d "%s"\n' % (side, n, out)
    return step


def add_pairs(new, step_ci, base_ci, base_sha, order="BSSB"):
    """Paired scoring (coordinator, 05:13Z): four pools in this one job on this one VM, so the VM-to-VM spread cancels in step/base.
    The main pool step is step 1. BSSB: base 1 before it, step 2 and base 2 at the end. SBBS: base 1, base 2, step 2 at the end.
    Pools get cheaper as the job runs, and not in a straight line (relock 11: ~341, 337, 325, 310 by position), so one order alone is
    biased (BSSB read an unchanged tree +1.5%); half the VMs run each order and the bias cancels."""
    b1, s2, b2 = pair_step(base_ci, "base", 1, base_sha), pair_step(step_ci, "step", 2, base_sha), pair_step(base_ci, "base", 2, base_sha)
    tail = s2 + b2 if order == "BSSB" else b1 + b2 + s2
    if order == "BSSB":
        i = new.index(POOL_START)
        new = new[:i] + b1 + new[i:]
    # end of the mise-tests job: the next top-level job, or the end of the file
    j = new.index("\n  mise-tests:\n")
    m = re.search(r"\n  [A-Za-z0-9_-]+:\s*\n", new[j + 2:])
    k = j + 2 + m.start() + 1 if m else len(new)
    body = new[:k].rstrip("\n") + "\n"
    return body + tail + ("\n" + new[k:] if m else "")


COUNT_START = """      - name: climb count, start (eslogger records every fork and exec until the count step)
        run: |
          mkdir -p "$RUNNER_TEMP/climb-count"
          sudo -b sh -c 'exec /usr/bin/eslogger exec fork > "$1/es.json" 2> "$1/es.err"' sh "$RUNNER_TEMP/climb-count"
          python3 -c "import time; time.sleep(4)"
"""
COUNT_END = """      - name: climb count, stop and weigh the pool's process tree
        if: ${{ !cancelled() }}
        run: |
          # eslogger writes behind the events, and stopping it loses what it has not written yet: relock 19-20 lost a varying tail of the
          # pool's last tests (homelab chat standing counted 59, 2855 and 6094). So start a marker after the pool and stop eslogger only once
          # the marker is in the trace; escount refuses a trace without it, and its gap count covers anything written out of order before it.
          /usr/bin/true climb-count-end-marker
          for _ in $(seq 300); do grep -q "climb-count-end-[m]arker" "$RUNNER_TEMP/climb-count/es.json" && break; python3 -c "import time; time.sleep(1)"; done
          sudo kill -INT $(pgrep -x eslogger) || true
          python3 -c "import time; time.sleep(3)"
          head -3 "$RUNNER_TEMP/climb-count/es.err" || true
          python3 .hill-climb/mac-tests/check/escount.py "$RUNNER_TEMP/climb-count/es.json" "$(cat "$RUNNER_TEMP/climb-count/root.pid")" .hill-climb/mac-tests/check/costs.json
          gzip -1 "$RUNNER_TEMP/climb-count/es.json"
      - name: climb count, keep the trace
        if: ${{ !cancelled() }}
        uses: actions/upload-artifact@v7
        with:
          name: climb-count
          path: ${{ runner.temp }}/climb-count
          retention-days: 3
"""


def add_count(new):
    """Relock 16 (coordinator 20:14Z, option 1): the score is a count of the work. eslogger runs from just before the main pool step to just after
    it; the pool step writes its shell's pid first (a builtin, no fork), and escount.py weighs every fork and exec in that process tree with the
    fixed costs in costs.json. The pair pools run outside that window and outside that tree."""
    i = new.index(POOL_START)
    a = "        run: |\n          scripts/mise-tests-par.py <<'EOF'\n"
    j = new.index(a, i)
    assert new.index("\n      - ", i + 1) > j, "pool step shape changed"
    new = new[:j] + "        run: |\n          echo $$ > \"$RUNNER_TEMP/climb-count/root.pid\"\n          scripts/mise-tests-par.py <<'EOF'\n" + new[j + len(a):]
    k = new.index("\n      - ", new.index(POOL_START) + 1) + 1
    # step-level comment lines just before the next step belong to that step (see pool_step)
    while True:
        prev = new.rfind("\n", 0, k - 1) + 1
        if re.match(r"^      #", new[prev:k]):
            k = prev
        else:
            break
    new = new[:k] + COUNT_END + new[k:]
    return new.replace(POOL_START, COUNT_START + POOL_START, 1)


PUSH_LOCK = threading.Lock()
APPEAR_WAIT_S = 15 * 60
DISPATCHED = []   # (marker, branch) of every run this scorer dispatched
RUN_IDS = {}      # marker -> run id, once seen


def cancel_own_runs():
    """On a scorer error: cancel every run this scorer dispatched that has not finished, found by its marker, so none is left holding a
    runner. Only runs whose title is one of this process's markers are touched."""
    for marker, branch in DISPATCHED:
        rs = json.loads(sh("gh", "run", "list", "-R", REPO, "-L", "50", "--json", "databaseId,displayTitle,status").stdout or "[]")
        for r in rs:
            if r.get("displayTitle") == marker and r["status"] != "completed":
                c = sh("gh", "run", "cancel", str(r["databaseId"]), "-R", REPO)
                print("CANCELLED own run %s (%s): %s" % (r["databaseId"], marker, "ok" if c.returncode == 0 else c.stderr.strip()), file=sys.stderr, flush=True)


def one_attempt(rootdir, keep=("plan", "mise-tests"), extra_job=None, branch=RUN_BRANCH):
    BRANCH = branch
    marker = "climb %s %s" % (branch, os.urandom(6).hex())
    commit = snapshot(rootdir, keep, extra_job, order="SBBS" if branch[-1:] in ("1", "3") else "BSSB", marker=marker)
    # The runs push one at a time: two pushes of the same new objects at once failed on GitHub's side three times (remote unpack failed, the
    # quarantine pack could not be renamed). That error, and only that one, gets one more push after the other has finished.
    with PUSH_LOCK:
        for attempt in (1, 2):
            p = sh("git", "push", "-q", "-f", "origin", "%s:refs/heads/%s" % (commit, BRANCH), cwd=rootdir)
            if p.returncode == 0 or "remote unpack failed" not in p.stderr:
                break
    if p.returncode:
        raise RuntimeError("push failed: " + p.stderr)
    d = sh("gh", "workflow", "run", "ci.yml", "-R", REPO, "--ref", BRANCH)
    if d.returncode:
        raise RuntimeError("dispatch failed: " + d.stderr)
    DISPATCHED.append((marker, BRANCH))
    # Relock 39: on 2026-12-02 a dispatched run took over a minute to show in `gh run list`, the old 60 s window gave up, and each try left a
    # run queued on a scarce macOS runner (three orphans). The run is found by the marker in its title (and its commit), and the wait backs
    # off from 5 s to 60 s for up to APPEAR_WAIT_S: a run that is slow to appear is waited for, never dropped and dispatched again.
    run_id, waited, pause = None, 0, 5
    while run_id is None:
        # unfiltered: on 2026-12-02 the branch, workflow, event and head_sha filters of the runs API lagged by over 30 min while the plain
        # newest-first list was current; the marker alone picks the run out
        rs = json.loads(sh("gh", "run", "list", "-R", REPO, "-L", "50", "--json", "databaseId,headSha,displayTitle").stdout or "[]")
        mine = [r["databaseId"] for r in rs if r.get("displayTitle") == marker and r["headSha"] == commit]
        if mine:
            run_id = max(mine)
            break
        if waited >= APPEAR_WAIT_S:
            raise RuntimeError("no run titled %r appeared in %d s" % (marker, waited))
        time.sleep(pause)
        waited += pause
        pause = min(pause * 2, 60)
    RUN_IDS[marker] = run_id
    print("run", run_id, "commit", commit[:10], "branch", BRANCH, flush=True)
    w = subprocess.run(["gh", "run", "watch", str(run_id), "-R", REPO, "--interval", "15"], capture_output=True, text=True, timeout=WAIT_FOR_RUNNER_S + 40 * 60)
    jobs = json.loads(sh("gh", "run", "view", str(run_id), "-R", REPO, "--json", "jobs").stdout)["jobs"]
    if extra_job:
        return run_id, [j for j in jobs if j["name"].startswith("mise-holdout")]
    job = next(j for j in jobs if j["name"] == "mise-tests")
    created = json.loads(sh("gh", "run", "view", str(run_id), "-R", REPO, "--json", "createdAt").stdout)["createdAt"]
    job["queued_s"] = secs({"startedAt": created, "completedAt": job["startedAt"]}) if job.get("startedAt") else None
    return run_id, job


def logtext(job_id):
    p = subprocess.run(["gh", "api", "--allow-escape-sequences", "repos/%s/actions/jobs/%s/logs" % (REPO, job_id)], capture_output=True, text=True)
    return re.sub(r"\x1b\[[0-9;]*m", "", p.stdout)


def secs(job):
    f = lambda s: datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ")
    return (f(job["completedAt"]) - f(job["startedAt"])).total_seconds()


def holdout(r):
    """The macOS mutant holdout on a snapshot of the tree: every mutant the baseline killed must still be killed. Exit 0 only then."""
    base = set((Path(__file__).resolve().parent / "baseline-killed.txt").read_text().split())
    job_yaml = (Path(__file__).resolve().parent / "holdout-job.yml").read_text()
    run_id, jobs = one_attempt(r, keep=("plan", "mise-holdout"), extra_job=job_yaml, branch=HOLDOUT_BRANCH)
    killed, seen = set(), set()
    for j in jobs:
        for kind, mid in re.findall(r"^(?:[0-9T:.Z-]* ?)(KILLED|SURVIVED) (m\d+)", logtext(j["databaseId"]), re.M):
            seen.add(mid)
            if kind == "KILLED":
                killed.add(mid)
    lost = sorted(base - killed)
    print("HOLDOUT run=%s killed=%d of baseline %d, lost=%d %s, mutants seen=%d" % (run_id, len(killed), len(base), len(lost), " ".join(lost), len(seen)))
    sys.exit(1 if lost or len(seen) < 54 else 0)


def scored(r, branch):
    """One measured run on its own branch. Returns a dict, or None when the job was cancelled or never got a runner."""
    for attempt in (1, 2):
        run_id, job = one_attempt(r, branch=branch)
        # Relock 27: GitHub cancels a job no hosted runner takes ("not acquired by Runner of type hosted even after multiple attempts",
        # macOS arm64 capacity; it voided 2 tries in a row on 2026-12-02). That job ran no step, so nothing was measured: dispatch once more.
        if job["conclusion"] == "cancelled" and not job.get("steps") and attempt == 1:
            print("NO-RUNNER run", run_id, "(the job never started; dispatching once more)", flush=True)
            continue
        if job["conclusion"] in ("success", "failure"):
            text = logtext(job["databaseId"])
            for _ in range(4):   # the job log can lag the job's end; an empty log is not a run with no tests
                if re.search(r"^[0-9T:.Z-]* ?Ran \d+ tests? in", text, re.M):
                    break
                time.sleep(10)
                text = logtext(job["databaseId"])
            else:
                print("no test output in the log of run %s; run not scored" % run_id, file=sys.stderr, flush=True)
                return None
            if job["conclusion"] == "failure" and attempt == 1 and re.search(r"\b429\b", text):
                print("FLAKE-429 run", run_id, "(not scored; retrying once)", flush=True)
                continue
            ran = sum(int(x) for x in re.findall(r"^[0-9T:.Z-]* ?Ran (\d+) tests? in", text, re.M))
            failed = re.findall(r"^[0-9T:.Z-]* ?((?:FAIL|ERROR): .*)$", text, re.M)
            # pool CPU: the sum of the per-command "cpu N s" that scripts/mise-tests-par.py prints for each suite (user+sys of the command)
            cpu = sum(int(x) for x in re.findall(r"\(exit -?\d+, \d+ s, cpu (\d+) s\)", text))
            # the golden-effects guard (owner, 04:08Z): every run of the two work-profile scripts must equal the locked golden
            golden_ok = bool(re.search(r"^[0-9T:.Z-]* ?GOLDEN ok ", text, re.M))
            if not golden_ok:
                failed = failed + ["GOLDEN: " + "; ".join(re.findall(r"^[0-9T:.Z-]* ?(GOLDEN DIFF .*)$", text, re.M)[:3])]
            found = re.findall(r"^[0-9T:.Z-]* ?PAIR (base|step) (\d) cpu=(\d+) ran=(\d+) failed=(\d+)$", text, re.M)
            pair = {(sd, int(n)): int(c) for sd, n, c, _, _ in found}
            pran = {(sd, int(n)): int(r_) for sd, n, _, r_, _ in found}
            # the main pool's tests: every "Ran" before the focus step (the focus test runs alone after the pool)
            fi = text.find("test_no_focus_steal.py")
            pool_ran = sum(int(x) for x in re.findall(r"^[0-9T:.Z-]* ?Ran (\d+) tests? in", text[:fi] if fi > 0 else text, re.M))
            for sd, n, _, r_, f_ in found:
                if int(f_):
                    failed = failed + ["PAIR %s %s: %s failed" % (sd, n, f_)]
            if pran.get(("step", 2)) != pool_ran:
                failed = failed + ["PAIR step 2 ran %s, the main pool %d" % (pran.get(("step", 2)), pool_ran)]
            if pran.get(("base", 1)) != pran.get(("base", 2)) or not pran.get(("base", 1)):
                failed = failed + ["PAIR base pools ran %s and %s" % (pran.get(("base", 1)), pran.get(("base", 2)))]
            pair[("step", 1)] = cpu
            # Relock 13 (coordinator 09:08Z): per-command ratios. Each pool command's cpu in the four pools of this one VM job:
            # r_c = (s1 + s2) / (b1 + b2), and the run's ratio is their geometric mean weighted by the command's base cpu, so one
            # command that ran slow in one pool moves the ratio by its share in log terms, not by its raw seconds.
            cmds = {}
            for sd, n, c, cmd in re.findall(r"^[0-9T:.Z-]* ?PAIRCMD (base|step) (\d) (\d+)\t(.*)$", text, re.M):
                cmds.setdefault(cmd, {})[(sd, int(n))] = int(c)
            # the main pool's own lines (the pair pools' output goes to files; only their PAIRCMD lines reach the log)
            for cmd, c in re.findall(r"^[0-9T:.Z-]* ?(?:##\[group\])?(python3 .*?) \(exit -?\d+, \d+ s, cpu (\d+) s\)$", text, re.M):
                cmds.setdefault(cmd, {})[("step", 1)] = int(c)
            num = den = 0.0
            for cmd, v in cmds.items():
                if len(v) == 4:
                    b, st = v[("base", 1)] + v[("base", 2)], v[("step", 1)] + v[("step", 2)]
                    if b > 0 and st > 0:
                        num += b * math.log(st / b)
                        den += b
            if len(pair) == 4 and all(pair.values()) and den:
                ratio = math.exp(num / den)
            else:
                ratio = None
                failed = failed + ["PAIR: missing pair pools %s" % sorted(pair)]
            # relock 16: the count of the main pool's process tree (escount.py in the count step)
            w = re.findall(r"^[0-9T:.Z-]* ?ESWEIGHT (\d+)$", text, re.M)
            c = re.findall(r"^[0-9T:.Z-]* ?ESCOUNT forks=(\d+) execs=(\d+)$", text, re.M)
            g = re.findall(r"^[0-9T:.Z-]* ?ESGAPS dropped=(\d+) of (\d+)$", text, re.M)
            tools = dict((t, int(k)) for t, k in re.findall(r"^[0-9T:.Z-]* ?ESEXEC (\S+) (\d+)$", text, re.M))
            left_out = sum(int(x) for x in re.findall(r"^[0-9T:.Z-]* ?unittest-except: (\d+) tests of ", text[:fi] if fi > 0 else text, re.M))
            return {"cmds": cmds, "left_out": left_out, "ratio": ratio, "pair": pair, "run": run_id, "ran": ran, "failed": failed, "queued": job.get("queued_s"), "seconds": secs(job), "cpu": cpu,
                    "weight": int(w[-1]) if w else None, "forks": int(c[-1][0]) if c else None, "execs": int(c[-1][1]) if c else None, "tools": tools, "dropped": ("%s of %s" % g[-1]) if g else None,
                    "errors": len(failed) + (1 if job["conclusion"] != "success" else 0) + (0 if w else 1)}
        print("job ended %s (no runner or cancelled), run %s" % (job["conclusion"], run_id), file=sys.stderr, flush=True)
        return None


CPU_GUARD = 1.05   # relock 28: same-VM step/base pool cpu ratio above this on every run undoes the step
INPROC_MS = 49100   # relock 34: measured, diag/inproc.py: median over 8 macos-15 VMs of (mean untraced base pool cpu - count), HEAD ed6934b8; was 66000 (relock 25 fit)
BANKED = os.path.join(os.path.dirname(os.path.abspath(__file__)), "banked.json")   # relock 29: per-line cpu credits of kept steps, see line_credit


LINE_MAP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "line-map.json")   # relock 33: repo file -> pool lines that run it (diag/linemap.py)


def touched_lines(r, cmds):
    """Relock 29 (lead, step 55) and relock 33 (lead, product code): the pool lines a step touches, or None when the step is not eligible
    for a per-line credit. A changed path in a pooled suite folder tests/<suite>/ touches that suite's lines that name no file (-p) or name
    a changed file; a changed helper (not test_*.py) touches every line of its suite. Any other changed path (product code) touches the
    lines line-map.json records as running it, taken from the newest eslogger trace by diag/linemap.py, not by hand. A changed path that is
    neither in a suite folder nor in the map makes the step not eligible: the lines it moves are unknown."""
    st = sh("git", "status", "--porcelain", "--untracked-files=all", "--", ".", ":!.hill-climb", cwd=r).stdout.splitlines()
    paths = [l[3:].split(" -> ")[-1].strip('"') for l in st if l.strip()]
    if not paths:
        return None
    mapped = json.load(open(LINE_MAP))["files"]
    suites, lines = {}, set()
    for p in paths:
        parts = p.split("/")
        if len(parts) >= 3 and parts[0] == "tests":
            suites.setdefault(parts[1], set()).add(parts[-1] if len(parts) == 3 else "")
        elif p in mapped:
            lines.update(c for c in mapped[p] if c in cmds)
        else:
            return None
    for cmd in cmds:
        m = re.search(r"discover -s tests/([^ /]+)", cmd)
        if not m or m.group(1) not in suites:
            continue
        files = suites[m.group(1)]
        pm = re.search(r" -p (\S+)", cmd)
        if not pm or pm.group(1) in files or any(not f.startswith("test_") for f in files):
            lines.add(cmd)
    return sorted(lines) or None


def line_credit(r, good, weight):
    """Relock 29 (lead, step 55, option b): for the lines a step touches, the same-VM cpu delta base minus step, per run
    ((b1 + b2) - (s1 + s2)) / 2, in ms. Both runs must agree in sign; the smaller delta (nearer zero) is used. The count already prices the
    touched lines' process starts, so its own change (BASE_WEIGHT - this count) is taken off: the step's net change in the score is then the
    measured cpu delta. Not eligible, or runs that disagree: 0."""
    lines = touched_lines(r, set().union(*(x["cmds"] for x in good)))
    if lines is None:
        print("CREDIT ms=0 (not eligible: a changed path neither in a pooled tests/<suite>/ folder nor in line-map.json, or no touched line)")
        return 0
    deltas = []
    for x in good:
        d = 0.0
        for cmd in lines:
            v = x["cmds"].get(cmd, {})
            if len(v) != 4:
                print("CREDIT ms=0 (run %s: line %s lacks a pool)" % (x["run"], cmd[:80]))
                return 0
            d += ((v[("base", 1)] + v[("base", 2)]) - (v[("step", 1)] + v[("step", 2)])) / 2.0 * 1000
        deltas.append(d)
    print("CREDIT lines=%d deltas_ms=%s (%s)" % (len(lines), " ".join("%.0f" % d for d in deltas), "; ".join(c[:70] for c in lines[:8])))
    if len(deltas) < 2 or not (all(d > 0 for d in deltas) or all(d < 0 for d in deltas)):
        print("CREDIT ms=0 (the runs do not agree in sign)")
        return 0
    d = min(deltas, key=abs)
    bk = json.load(open(BANKED))
    ls = sh("git", "ls-tree", "HEAD", cwd=r).stdout.splitlines(keepends=True)
    tree = hashlib.sha1("".join(l for l in ls if not l.rstrip("\n").endswith("\t.hill-climb")).encode()).hexdigest()
    if tree != bk.get("base_tree"):   # relock 36: base_weight is the count of the tree it names; any other HEAD makes it stale
        print("CREDIT ms=0 (base_weight is stale: it is the count of tree %s, HEAD is %s; relock to measure it)" % (bk.get("base_tree"), tree))
        return 0
    gain = bk["base_weight"] - weight
    print("CREDIT ms=%.0f (cpu delta %.0f less the count's own change %.0f)" % (d - gain, d, gain))
    return d - gain
LINUX_COVERED = Path(__file__).resolve().parent / "linux-covered.json"


def linux_credit(r, text_pool_counts):
    """Relock 24 (lead 02:2xZ, the dedup lever): a test class the macOS pool leaves to the Linux tests job (the list ci.yml's MISE_TESTS_EXCEPT
    names) counts toward WORK only when this locked evidence has it and every frozen mutant it kills on macOS the Linux run kills too (the
    lead's condition 1). A listed class with no evidence, or with a mutant only macOS kills, is an error. The credit is the locked test count;
    the pool's own unittest-except lines must report the same number of tests left out, so a list that leaves out more than the evidence
    covers is an error too."""
    ci = (Path(r) / ".github/workflows/ci.yml").read_text()
    m = re.search(r"^ +MISE_TESTS_EXCEPT: *(\S*)", ci, re.M)
    name = m.group(1).strip("'\"") if m else ""
    if not name:
        return 0, [] if not any(text_pool_counts) else ["the pool left tests to Linux with MISE_TESTS_EXCEPT unset"]
    ev = json.loads(LINUX_COVERED.read_text())
    n, bad = 0, []
    for line in (Path(r) / name).read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        key = " ".join(line.split())
        e = ev.get(key)
        if e is None:
            bad.append("%s is left to Linux with no locked evidence" % key)
            continue
        lost = sorted(set(e["mac_kills"]) - set(e["linux_kills"]))
        if lost:
            bad.append("%s is left to Linux but only macOS kills %s" % (key, ", ".join(lost)))
            continue
        n += e["tests"]
    if not bad and any(got != n for got in text_pool_counts):
        bad.append("the pool left out %s tests in its runs, the locked evidence covers %d" % (text_pool_counts, n))
    return n, bad


def removed_ids(r):
    lst = Path(r) / ".hill-climb/mac-tests/removed.tsv"
    return {l.split("\t")[0] for l in lst.read_text().splitlines() if l.strip()} if lst.exists() else set()


def golden_locked(r):
    """The tree's tests/golden-effects must be byte for byte the copy locked in this check: a step cannot move the golden. The one change
    allowed (relock 13): the records of a test listed in removed.tsv are dropped, and nothing else moves. removed_credit checks each listed
    removal against the kill table, and an unverified one is an error."""
    tree = Path(r) / "tests/golden-effects"
    gone = removed_ids(r)

    def matches(here):
        names = sorted(p.name for p in here.glob("*.jsonl"))

        def expect(n):
            return "".join(l for l in (here / n).read_text().splitlines(True) if json.loads(l)["test"] not in gone).encode()
        return names and names == sorted(p.name for p in tree.glob("*.jsonl")) and all(expect(n) == (tree / n).read_bytes() for n in names)
    # Relock 30 (lead, step 55): golden-next is a second golden, reviewed and locked here, that a named step may bring into the tree. It
    # exists only for a step whose capture differs from the golden in fixture fields and not in any effect (step 55: the seed files the test
    # lays down; every argv, output and git record equal). The relock that banks that step makes it the golden and removes golden-next.
    nxt = Path(__file__).resolve().parent / "golden-next"
    # Relock 35 (lead, 2026-12-02): the golden's compare (scripts/golden-effects.py) and its recorder (tests/support/golden_effects.py) are part
    # of the check, locked here byte for byte. The tree has either the old pair with the golden, or the loosened pair with golden-next (the same
    # records, the stubs' call logs kept line by line, capture run 46856807191). The loosened compare lets read-only git and chezmoi calls change
    # in number and argv; every effect still compares exactly, and golden_selftest.py proves on golden-next that it fails on each kind of change.
    here = Path(__file__).resolve().parent

    def pair(suffix):
        return all((Path(r) / rel).read_bytes() == (here / (name + suffix + ".py")).read_bytes()
                   for rel, name in (("scripts/golden-effects.py", "golden-effects"), ("tests/support/golden_effects.py", "golden_effects_rec")))
    return (pair("-old") and matches(here / "golden")) or (pair("") and nxt.is_dir() and matches(nxt))


# Relock 14: one locked kill table per suite (check/kill-tables/<suite>.json, killmatrix.py output); the tree's copy is tests/<suite>/kill-table.json.
KILL_TABLES = Path(__file__).resolve().parent / "kill-tables"


def present_ids(r, suite, ids):
    """The ids (module.Class.method) whose method is still defined inside its class in tests/<suite>/<module>.py."""
    out, texts = set(), {}
    for tid in ids:
        mod, cls, meth = tid.rsplit(".", 2)
        if mod not in texts:
            f = Path(r) / "tests" / suite / (mod + ".py")
            texts[mod] = f.read_text() if f.exists() else ""
        m = re.search(r"(?ms)^class %s\b.*?(?=^class |\Z)" % re.escape(cls), texts[mod])
        if m and re.search(r"(?m)^    def %s\(" % re.escape(meth), m.group(0)):
            out.add(tid)
    return out


def removed_credit(r):
    """Relock 13/14 (coordinator 08:06Z and 12:33Z, owner 03:44Z mutant rule): a test may leave only when the tests that stay kill every
    mutant it kills. .hill-climb/mac-tests/removed.tsv lists each removed id (id, step, reason); the suite's kill table (killmatrix output,
    in the commit at tests/<suite>/kill-table.json, equal to the copy locked in check/kill-tables) gives each test's kills. A listed id
    counts toward WORK only when exactly one locked table has it, it is gone from its class, it kills at least one mutant (a test that
    kills none is a gap in the mutant set, not a removal), and every mutant it killed is killed by a test still present. Else an error."""
    lst = Path(r) / ".hill-climb/mac-tests/removed.tsv"
    if not lst.exists():
        return 0, []
    tables, bad = {}, []
    for f in sorted(KILL_TABLES.glob("*.json")):
        suite = f.stem
        locked = f.read_text()
        tree = Path(r) / "tests" / suite / "kill-table.json"
        if not tree.exists() or tree.read_text() != locked:
            bad.append("tests/%s/kill-table.json is missing or differs from the locked kill table" % suite)
            continue
        kt = json.loads(locked)
        present = present_ids(r, suite, kt["cost"])
        left = {m for m, ids in kt["kills"].items() if any(t in present for t in ids)}
        tables[suite] = (kt, present, left)
    if bad:
        return 0, bad
    n = 0
    for line in lst.read_text().splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        tid = line.split("\t")[0]
        found = [s for s, (kt, _, _) in tables.items() if tid in kt["cost"]]
        if len(found) != 1:
            bad.append("%s: in %d kill tables, not exactly one" % (tid, len(found)))
            continue
        kt, present, left = tables[found[0]]
        mine = [m for m, ids in kt["kills"].items() if tid in ids]
        if tid in present:
            bad.append("%s: listed as removed but still in the test file" % tid)
        elif not mine:
            bad.append("%s: kills no mutant (a gap in the mutant set, not a removal)" % tid)
        else:
            lost = [m for m in mine if m not in left]
            if lost:
                bad.append("%s: its removal loses mutants %s" % (tid, lost))
            else:
                n += 1
    return n, bad


def main():
    from concurrent.futures import ThreadPoolExecutor
    r = root()
    if not golden_locked(r):
        print("tests/golden-effects differs from the golden locked in the check", file=sys.stderr)
        print("ERRORS n=1")
        sys.exit(3)
    # Relock 35: the loosened golden compare must still fail on every kind of changed effect (a dropped git or chezmoi write, a launchctl call,
    # stdout, stderr, rc, a written file) and pass when only reads change. Run before any scoring; a fail is an error.
    here = Path(__file__).resolve().parent
    st = subprocess.run([sys.executable, "-B", str(here / "golden_selftest.py"), str(here / "golden-effects.py"), str(here / "golden-next")],
                        capture_output=True, text=True)
    print((st.stdout.strip().splitlines() or ["SELFTEST no output: " + st.stderr.strip()[-300:]])[-1])
    if st.returncode:
        print(st.stdout + st.stderr, file=sys.stderr)
        print("ERRORS n=1")
        sys.exit(3)
    if "--holdout" in sys.argv:
        holdout(r)
        return
    with ThreadPoolExecutor(RUNS) as pool:
        results = list(pool.map(lambda i: scored(r, "%s-%d" % (RUN_BRANCH, i)), range(RUNS)))
    good = [x for x in results if x]
    for x in good:
        print("RUN %s cpu=%d seconds=%.0f queued=%s errors=%d ran=%d ratio=%s pair=b1 %s s1 %s s2 %s b2 %s %s" % (x["run"], x["cpu"], x["seconds"], x["queued"], x["errors"], x["ran"],
              "%.4f" % x["ratio"] if x["ratio"] else None, *(x["pair"].get(k) for k in (("base", 1), ("step", 1), ("step", 2), ("base", 2))), "; ".join(f[:140] for f in x["failed"])))
    if len(good) < 2:
        print("fewer than 2 of %d runs finished" % RUNS, file=sys.stderr)
        sys.exit(4)
    med = lambda v: v[len(v) // 2] if len(v) % 2 else sum(v[len(v) // 2 - 1:len(v) // 2 + 1]) / 2
    secs_sorted = sorted(x["seconds"] for x in good)
    cpu_sorted = sorted(x["cpu"] for x in good)
    print("SPREAD seconds min=%.0f median=%.0f max=%.0f; cpu min=%d max=%d of %d runs" % (secs_sorted[0], med(secs_sorted), secs_sorted[-1], cpu_sorted[0], cpu_sorted[-1], len(good)))
    credit, bad = removed_credit(r)
    lcredit, lbad = linux_credit(r, [x["left_out"] for x in good])
    credit, bad = credit + lcredit, bad + lbad
    if lcredit:
        print("LINUX credit=%d (tests the macOS pool leaves to the Linux job, locked evidence)" % lcredit)
    for b in bad:
        print("REMOVED " + b, file=sys.stderr)
    print("WORK ran=%d" % (min(x["ran"] for x in good) + credit))
    errors = max(x["errors"] for x in good) + len(bad)
    # Scored on pool CPU-s, not wall (coordinator, 03:30Z): the cut the bar needs is a CPU cut, and CPU is steadier than wall on the runner.
    # Paired (coordinator, 05:13Z): each VM runs base, step, step, base pools; its ratio step/base cancels that VM's speed. Score = the best so far
    # times the median ratio, so a step is kept only when it beats its own base on the same machines. The relock measures base against base.
    # Relock 16 (coordinator 20:14Z, option 1): the score is the count of the work, steady across VMs, so steps under 5% show. Every fork and exec
    # in the main pool's process tree, each weighed by a fixed cost (costs.json); start_ms is that sum in cpu-ms. It sees process starts inside
    # scripts too, but not work inside one process: the timed pool cpu (PAIRED, informational now) and the whole job stay the holdout for that.
    ratios = sorted(x["ratio"] for x in good if x["ratio"])
    if ratios:
        print("PAIRED ratios=%s median=%.4f (timed pool cpu, step/base on one VM; not the score)" % (" ".join("%.4f" % q for q in ratios), med(ratios)))
    # Relock 25 (lead, CPU drift): CPU is the limit, so the same-VM pair is a guard. A step whose step/base cpu ratio is above 1.0 on every
    # run's VM is undone, whatever the count says (step 49 kept a count gain at ratios 1.10 and 1.16).
    # A relock pairs base with base (nothing outside .hill-climb differs from HEAD), so there is no step to undo and the guard is off.
    changed = sh("git", "status", "--porcelain", "--untracked-files=all", "--", ".", ":!.hill-climb", cwd=r).stdout.strip()
    # Relock 28 (lead): the bar is 1.05, not 1.0. Base against itself read 0.97, 1.02, 1.03 and 1.07 (relocks 26-27), so at 1.0 about one
    # neutral step in four was undone.
    if changed and len(ratios) == len(good) and all(q > CPU_GUARD for q in ratios):
        print("CPU guard: step/base pool cpu above %.2f on every VM pair (%s)" % (CPU_GUARD, " ".join("%.4f" % q for q in ratios)), file=sys.stderr)
        errors += 1
    print("ERRORS n=%d" % errors)
    weights = sorted(x["weight"] for x in good if x["weight"])
    if not weights:
        print("no run gave a count", file=sys.stderr)
        sys.exit(4)
    for x in good:
        print("COUNT run %s weight=%s forks=%s execs=%s dropped=%s top=%s" % (x["run"], x["weight"], x["forks"], x["execs"], x["dropped"],
              " ".join("%s:%d" % kv for kv in sorted(x["tools"].items(), key=lambda kv: -kv[1])[:12])))
    print("SPREAD weight min=%d max=%d (%.2f%%)" % (weights[0], weights[-1], 100.0 * (weights[-1] - weights[0]) / weights[0]))
    # Relock 25 (lead, CPU drift): the count left out the CPU spent inside processes (Python tests' own work, chezmoi past its start), about
    # 66 of the pool's ~207 cpu-s (fit on 5 traced runs). So a cut of 18% in the count was about 10% of real CPU. INPROC_MS adds that part back
    # as a locked constant: the score now tracks pool CPU, and a step's gain is its share of the real total. A step that cuts in-process work
    # gets no count credit until a relock remeasures INPROC_MS; the CPU guard below still sees it.
    print("INPROC ms=%d (locked, in-process cpu the count does not see)" % INPROC_MS)
    # Relock 29 (lead): in-process cpu of the touched lines is credited from the same-VM pairs (line_credit); a kept step's credit is banked
    # in banked.json by the next relock, so later steps are scored against it.
    banked = sum(b["credit_ms"] for b in json.load(open(BANKED))["banked"])
    credit = line_credit(r, good, med(weights)) if changed else 0
    print("BANKED ms=%.0f" % banked)
    print("SCORE start_ms=%.0f" % (med(weights) + INPROC_MS - banked - credit))


try:
    main()
except BaseException:
    if DISPATCHED:
        cancel_own_runs()
    raise
