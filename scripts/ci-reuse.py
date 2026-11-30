#!/usr/bin/env python3
"""Is this tree already tested? One full run per merge, not two (dotfiles issue 1116).

    python3 scripts/ci-reuse.py --repo OWNER/REPO --tree TREE [--github-output FILE]

A pull request's `tests` job ends by uploading an artifact named `tested-tree-<tree>`, where <tree> is the git tree its run checked out and tested in full.
On a push to main this script looks for that name with the tree of the pushed commit. It prints `reuse <run id>` and writes `run=<id>` to --github-output
when a run of this workflow qualifies, and prints `run the suite` and writes `run=` when none does. Only an answer of `run=<id>` lets the workflow skip the
heavy jobs, so every doubt (no artifact, a gh failure, an unreadable answer) runs the suite: the check can cost a run, never skip one it should have made.

A run qualifies when all of these hold, each read from GitHub here:
  1. the artifact is not expired and belongs to a run of this repository itself, not a fork's;
  2. that run is a pull_request run of .github/workflows/ci.yml, finished, whose conclusion is success on its latest attempt;
  3. its `tests` and `mise-tests` jobs each ended `success` (a skipped job proves nothing), so a run that was itself a reuse never vouches for the next one.
The artifact is uploaded only by a `tests` job that ran every suite (scripts/ci-linux.sh), after it passed.
"""
import argparse
import json
import subprocess
import sys

WORKFLOW_PATH = ".github/workflows/ci.yml"
ARTIFACT_PREFIX = "tested-tree-"
REQUIRED_JOBS = ("tests", "mise-tests")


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
    if (run.get("head_repository") or {}).get("id") != (run.get("repository") or {}).get("id"):
        return f"run {run_id} is from a fork"
    if run.get("status") != "completed" or run.get("conclusion") != "success":
        return f"run {run_id} is {run.get('conclusion') or run.get('status')}, not success"
    jobs = {j["name"]: j.get("conclusion") for j in api(f"repos/{repo}/actions/runs/{run_id}/jobs?filter=latest&per_page=100")["jobs"]}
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
        if run_id is None:
            continue
        reason = qualifies(repo, run_id)
        if reason is None:
            return run_id, []
        why.append(reason)
    return None, why or [f"no pull_request run recorded tree {tree[:12]}"]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--repo", required=True)
    ap.add_argument("--tree", required=True)
    ap.add_argument("--github-output")
    args = ap.parse_args(argv)
    try:
        run_id, why = find(args.repo, args.tree)
    except (RuntimeError, KeyError, TypeError) as e:   # any doubt runs the suite
        run_id, why = None, [f"could not tell ({e})"]
    if run_id is None:
        print("run the suite: " + "; ".join(why))
    else:
        print(f"reuse {run_id}: pull_request run {run_id} passed the whole suite on tree {args.tree}")
    if args.github_output:
        with open(args.github_output, "a") as f:
            f.write(f"run={run_id or ''}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
