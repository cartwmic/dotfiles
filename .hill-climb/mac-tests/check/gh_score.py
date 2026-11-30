#!/usr/bin/env python3
"""Per-step check for the macOS mise-tests climb: run the real job on a GitHub macOS runner and print its wall-clock.

Takes the working tree as it is (tracked and untracked, not ignored), commits it to a private ref on a throwaway branch with every job in
.github/workflows/ci.yml except `mise-tests` (and `plan`, which it needs) switched off, pushes that branch, dispatches the workflow on it, waits for
the mise-tests job and prints, as the last lines:
    WORK ran=<tests run, all suites>
    ERRORS n=<failed tests, plus 1 when the job did not end green>
    SCORE seconds=<mise-tests job, started_at to completed_at>
A 429 from a tool download is retried once and printed as FLAKE-429 (the failed attempt is not scored). No sleep loops: gh run watch does the waiting.
Never touches the climb branch or the working tree. Needs gh logged in and push access to origin.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

REPO = "cartwmic/dotfiles"
BRANCH = "mac-climb-holdout" if "--holdout" in sys.argv else "mac-climb-run"
WAIT_FOR_RUNNER_S = 15 * 60


def sh(*a, **kw):
    return subprocess.run(list(a), capture_output=True, text=True, **kw)


def root():
    return sh("git", "rev-parse", "--show-toplevel").stdout.strip()


def snapshot(rootdir, keep=("plan", "mise-tests"), extra_job=None):
    """A commit of the working tree on a private index, with the other jobs disabled. Returns the commit id."""
    idx = tempfile.mktemp(prefix="climbidx.")
    env = dict(os.environ, GIT_INDEX_FILE=idx)
    try:
        subprocess.run(["git", "read-tree", "HEAD"], cwd=rootdir, env=env, check=True)
        subprocess.run(["git", "add", "-A", "-f", "--", ".hill-climb/mac-tests/check", ".hill-climb/mac-tests/holdout/index.tsv", ".hill-climb/mac-tests/holdout/run.sh", ".hill-climb/mac-tests/holdout/*.patch", "."], cwd=rootdir, env=env, check=True)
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
    if extra_job:
        new = new.rstrip("\n") + "\n\n" + extra_job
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


def one_attempt(rootdir, keep=("plan", "mise-tests"), extra_job=None):
    commit = snapshot(rootdir, keep, extra_job)
    p = sh("git", "push", "-q", "-f", "origin", "%s:refs/heads/%s" % (commit, BRANCH), cwd=rootdir)
    if p.returncode:
        print("push failed:", p.stderr, file=sys.stderr)
        sys.exit(3)
    before = {r["databaseId"] for r in json.loads(sh("gh", "run", "list", "-R", REPO, "-w", "CI", "-b", BRANCH, "-L", "20", "--json", "databaseId").stdout or "[]")}
    d = sh("gh", "workflow", "run", "ci.yml", "-R", REPO, "--ref", BRANCH)
    if d.returncode:
        print("dispatch failed:", d.stderr, file=sys.stderr)
        sys.exit(3)
    run_id = None
    for _ in range(30):
        rs = json.loads(sh("gh", "run", "list", "-R", REPO, "-w", "CI", "-b", BRANCH, "-L", "20", "--json", "databaseId,headSha").stdout or "[]")
        new = [r["databaseId"] for r in rs if r["databaseId"] not in before and r["headSha"] == commit]
        if new:
            run_id = max(new)
            break
        time.sleep(2)
    if not run_id:
        print("no run appeared", file=sys.stderr)
        sys.exit(3)
    print("run", run_id, "commit", commit[:10], flush=True)
    w = subprocess.run(["gh", "run", "watch", str(run_id), "-R", REPO, "--interval", "15"], capture_output=True, text=True, timeout=WAIT_FOR_RUNNER_S + 40 * 60)
    jobs = json.loads(sh("gh", "run", "view", str(run_id), "-R", REPO, "--json", "jobs").stdout)["jobs"]
    if extra_job:
        return run_id, [j for j in jobs if j["name"].startswith("mise-holdout")]
    job = next(j for j in jobs if j["name"] == "mise-tests")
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
    run_id, jobs = one_attempt(r, keep=("plan", "mise-holdout"), extra_job=job_yaml)
    killed, seen = set(), set()
    for j in jobs:
        for kind, mid in re.findall(r"^(?:[0-9T:.Z-]* ?)(KILLED|SURVIVED) (m\d+)", logtext(j["databaseId"]), re.M):
            seen.add(mid)
            if kind == "KILLED":
                killed.add(mid)
    lost = sorted(base - killed)
    print("HOLDOUT run=%s killed=%d of baseline %d, lost=%d %s, mutants seen=%d" % (run_id, len(killed), len(base), len(lost), " ".join(lost), len(seen)))
    sys.exit(1 if lost or len(seen) < 54 else 0)


def main():
    r = root()
    if "--holdout" in sys.argv:
        holdout(r)
        return
    for attempt in (1, 2):
        run_id, job = one_attempt(r)
        if job["conclusion"] in ("success", "failure"):
            text = logtext(job["databaseId"])
            if job["conclusion"] == "failure" and attempt == 1 and re.search(r"\b429\b", text):
                print("FLAKE-429 run", run_id, "(not scored; retrying once)", flush=True)
                continue
            ran = sum(int(x) for x in re.findall(r"^[0-9T:.Z-]* ?Ran (\d+) tests? in", text, re.M))
            failed = len(re.findall(r"^[0-9T:.Z-]* ?(?:FAIL|ERROR): ", text, re.M))
            errors = failed + (1 if job["conclusion"] != "success" else 0)
            print("WORK ran=%d" % ran)
            print("ERRORS n=%d" % errors)
            print("SCORE seconds=%.0f" % secs(job))
            return
        print("job ended %s (no runner or cancelled)" % job["conclusion"], file=sys.stderr)
        sys.exit(4)


main()
