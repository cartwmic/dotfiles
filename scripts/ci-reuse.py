#!/usr/bin/env python3
"""Is this tree already tested? One full run per merge, not two (dotfiles issue 1116).

    python3 scripts/ci-reuse.py --repo OWNER/REPO [--tree TREE] --attempt N [--github-output FILE]

TREE is a git tree hash; left out, it is the tree of HEAD in the current folder.

A pull request's first Linux job ends by uploading an artifact named `tested-tree-<tree>`, where <tree> is the git tree its run checked out and tested in full.
On a push to main this script looks for that name with the tree of the pushed commit. It prints `reuse <run id>` and writes `run=<id>` to --github-output
when a run of this workflow qualifies, and prints `run the suite` and writes `run=` when none does. Only an answer of `run=<id>` lets the workflow skip the
heavy jobs, so every doubt (no artifact, a gh failure, an unreadable answer, a re-run attempt) runs the suite: the check can cost a run, never skip one it should have made.
Every answer is also appended as one JSON line to $XDG_STATE_HOME/ci-reuse/log.jsonl (default ~/.local/state): the UTC time, decision (`reuse` or `run`), the reused run id, the
reasons a run was chosen, the tree, the repository, and the attempt, run and event of this workflow run. CI keeps that file as the artifact `ci-reuse-log`.

A run qualifies when all of these hold, each read from GitHub here:
  1. the artifact is not expired and belongs to a run of this repository itself, not a fork's;
  2. that run is a pull_request run of .github/workflows/ci.yml, finished, whose conclusion is success on its latest attempt;
  3. each Linux and macOS shard, pr-checks, release-pins and ci-ok ended `success` (a skipped job proves nothing), so a run that was itself a reuse never vouches for the next one.
The artifact identifies the tree. It cannot prove success by itself.
"""
import argparse
import datetime
import json
import os
import subprocess
import sys
from pathlib import Path

WORKFLOW_PATH = ".github/workflows/ci.yml"
ARTIFACT_PREFIX = "tested-tree-"
REQUIRED_JOBS = ("pr-checks", "release-pins", "ci-ok",
                 *(f"mise-tests-{n}" for n in range(1, 5)),
                 *(f"linux-{n}" for n in range(1, 12)))


def api(path):
    """The JSON of one `gh api` read; raises RuntimeError when gh fails or answers anything else."""
    r = subprocess.run(["gh", "api", path], capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(f"gh api {path} failed: {r.stderr.strip() or r.stdout.strip()}")
    try:
        return json.loads(r.stdout)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"gh api {path} returned non-JSON: {e}")


def qualifies(repo, run_id):
    """Why run `run_id` cannot vouch for a tree (a sentence), or None when it can."""
    run = api(f"repos/{repo}/actions/runs/{run_id}")
    if run.get("path") != WORKFLOW_PATH or run.get("event") != "pull_request":
        return f"run {run_id} is not a pull_request run of {WORKFLOW_PATH}"
    repo_id = (run.get("repository") or {}).get("id")
    if not repo_id or (run.get("head_repository") or {}).get("id") != repo_id:
        return f"run {run_id} is from a fork"
    if run.get("status") != "completed" or run.get("conclusion") != "success":
        return f"run {run_id} is {run.get('conclusion') or run.get('status')}, not success"
    page = api(f"repos/{repo}/actions/runs/{run_id}/jobs?filter=latest&per_page=100")
    jobs = {j["name"]: j.get("conclusion") for j in page["jobs"]}
    if len(jobs) != len(page["jobs"]) or page.get("total_count", len(jobs)) != len(jobs):
        return f"run {run_id} has duplicate or missing jobs"
    for name in REQUIRED_JOBS:
        if jobs.get(name) != "success":
            return f"run {run_id} job {name} is {jobs.get(name) or 'missing'}, not success"
    return None


def find(repo, tree):
    """(run id, why) for the newest qualifying run that tested `tree`, or (None, the reasons it found none)."""
    rows = api(f"repos/{repo}/actions/artifacts?name={ARTIFACT_PREFIX}{tree}&per_page=30").get("artifacts", [])
    why = []
    for row in sorted(rows, key=lambda r: r["id"], reverse=True):   # artifact ids grow with time
        if row.get("expired") or row.get("name") != ARTIFACT_PREFIX + tree:
            continue
        run_id = (row.get("workflow_run") or {}).get("id")
        if type(run_id) is not int or run_id <= 0:
            continue
        reason = qualifies(repo, run_id)
        if reason is None:
            return run_id, []
        why.append(reason)
    return None, why or [f"no pull_request run recorded tree {tree[:12]}"]


def log_answer(row):
    """Append `row` as one JSON line to $XDG_STATE_HOME/ci-reuse/log.jsonl. A log that cannot be written is said on stderr and never changes the answer."""
    path = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "ci-reuse" / "log.jsonl"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a") as f:
            f.write(json.dumps(row, sort_keys=True) + "\n")
    except OSError as e:
        print(f"ci-reuse: could not write {path}: {e}", file=sys.stderr)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--repo", required=True)
    ap.add_argument("--tree", help="the git tree to look for (default: the tree of HEAD here)")
    ap.add_argument("--attempt", required=True, help="github.run_attempt of this workflow run: only attempt 1 may reuse")
    ap.add_argument("--github-output")
    args = ap.parse_args(argv)
    if not args.tree:
        r = subprocess.run(["git", "rev-parse", "HEAD^{tree}"], capture_output=True, text=True)
        if r.returncode:
            ap.error("--tree is needed outside a git checkout: " + r.stderr.strip())
        args.tree = r.stdout.strip()
    if args.attempt != "1":   # a re-run of a run that was red must run the suite, not find the record and go green untested
        run_id, why = None, [f"attempt {args.attempt} of this run is a re-run"]
    else:
        try:
            run_id, why = find(args.repo, args.tree)
        except (RuntimeError, KeyError, TypeError, AttributeError) as e:   # any doubt runs the suite
            run_id, why = None, [f"could not tell ({e})"]
    if run_id is None:
        print("run the suite: " + "; ".join(why))
    else:
        print(f"reuse {run_id}: pull_request run {run_id} passed the whole suite on tree {args.tree}")
    log_answer({"ts": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "decision": "reuse" if run_id else "run", "run": run_id,
                "why": why, "tree": args.tree, "repo": args.repo, "attempt": args.attempt,
                "workflow_run": os.environ.get("GITHUB_RUN_ID"), "event": os.environ.get("GITHUB_EVENT_NAME")})
    if args.github_output:
        with open(args.github_output, "a") as f:
            f.write(f"run={run_id or ''}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
