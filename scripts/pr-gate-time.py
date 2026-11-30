#!/usr/bin/env python3
"""pr-gate-time.py: log how long a merged pull request waited on the `tests` job, and what main said after the merge.

    python3 scripts/pr-gate-time.py [--repo OWNER/REPO] [--out FILE] (--pr N | --recent N)

The measures for the pull-request gate (scripts/test-changed --ci in .github/workflows/ci.yml). For each merged pull request it appends, to --out (default
$PR_GATE_TIMES, else ~/.local/share/pr-gate-time/measures.jsonl), up to two JSON lines, one each time:
  kind "pr-gate-time"  the `tests` job wall seconds of the pull request's last CI run on its final head, and its mode: `selected` (scripts/test-changed --ci ran the
                       suites the change can affect) or `full` (the whole suite ran: a fallback, or the switch CI_FULL_ON_PR). The mode is read from the run: the step that
                       records a passed whole-suite tree runs only in `full` mode.
  kind "main-after-merge"  the conclusion of the `tests` job of main's run on the merge commit, once that run has finished. A pull request whose gate passed and
                       whose main run failed is a miss of the selection: two in the first ten merges is the number that changes course.
It never writes a line it already wrote (same kind, repo and pr), so `--recent 30` can run any time. A pull request whose run cannot be read is named on stderr and
skipped, and a later run tries again. Needs `gh` logged in. Exit 0 whatever it logged, 2 on bad arguments.
"""
import argparse
import datetime
import json
import os
import subprocess
import sys

DEFAULT_OUT = os.path.join(os.path.expanduser("~"), ".local/share/pr-gate-time/measures.jsonl")
WORKFLOW = ".github/workflows/ci.yml"
FULL_RECORD_STEP = "Record the tree this run passed in full"


def gh(*args):
    r = subprocess.run(["gh", *args], capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError("gh %s failed: %s" % (" ".join(args[:2]), (r.stderr or r.stdout).strip()))
    return json.loads(r.stdout) if r.stdout.strip() else None


def seconds(job):
    parse = lambda t: datetime.datetime.fromisoformat(t.replace("Z", "+00:00"))
    return int((parse(job["completed_at"]) - parse(job["started_at"])).total_seconds())


def tests_job(repo, sha, event):
    """(run, `tests` job) of the newest finished ci.yml run for this commit and event. The job is None when the run skipped it (a push to main that reused a pull request run); both are None without a finished run."""
    runs = gh("api", "repos/%s/actions/runs?head_sha=%s&event=%s&per_page=30" % (repo, sha, event))["workflow_runs"]
    runs = sorted((r for r in runs if r.get("path") == WORKFLOW and r.get("status") == "completed"), key=lambda r: r["id"], reverse=True)
    for run in runs:
        for job in gh("api", "repos/%s/actions/runs/%s/jobs?filter=latest&per_page=100" % (repo, run["id"]))["jobs"]:
            if job["name"] == "tests" and job.get("completed_at") and job.get("conclusion") != "skipped":
                return run, job
    return (runs[0], None) if runs else (None, None)


def logged(out):
    seen = set()
    if os.path.exists(out):
        for line in open(out):
            try:
                d = json.loads(line)
                seen.add((d.get("kind"), d.get("repo"), d.get("pr")))
            except ValueError:
                pass
    return seen


def main(argv):
    p = argparse.ArgumentParser(prog="pr-gate-time.py", add_help=True)
    p.add_argument("--repo", default="cartwmic/dotfiles")
    p.add_argument("--out", default=os.environ.get("PR_GATE_TIMES") or DEFAULT_OUT)
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--pr", type=int)
    group.add_argument("--recent", type=int)
    try:
        args = p.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code else 0
    short = args.repo.split("/")[-1]
    fields = "number,mergedAt,headRefOid,mergeCommit,title"
    try:
        prs = [gh("pr", "view", str(args.pr), "--repo", args.repo, "--json", fields)] if args.pr else \
            gh("pr", "list", "--repo", args.repo, "--state", "merged", "--limit", str(args.recent), "--json", fields)
    except RuntimeError as e:
        print("pr-gate-time: %s" % e, file=sys.stderr)
        return 0
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    seen = logged(args.out)
    for pr in sorted(prs, key=lambda x: x["number"]):
        n = pr["number"]
        if not pr.get("mergedAt"):
            print("pr-gate-time: #%d is not merged" % n, file=sys.stderr)
            continue
        try:
            if ("pr-gate-time", short, n) not in seen:
                run, job = tests_job(args.repo, pr["headRefOid"], "pull_request")
                if job:
                    steps = {s["name"]: s.get("conclusion") for s in job.get("steps", [])}
                    mode = "full" if steps.get(FULL_RECORD_STEP) == "success" else "selected"
                    line = {"kind": "pr-gate-time", "repo": short, "pr": n, "merged_at": pr["mergedAt"], "head": pr["headRefOid"], "run": run["id"],
                            "tests_job_seconds": seconds(job), "conclusion": job.get("conclusion"), "mode": mode}
                    open(args.out, "a").write(json.dumps(line, sort_keys=True) + "\n")
                    print("pr-gate-time: #%d tests %d s (%s)" % (n, line["tests_job_seconds"], mode))
                else:
                    print("pr-gate-time: #%d has no finished `tests` job on its head yet" % n, file=sys.stderr)
            merge = (pr.get("mergeCommit") or {}).get("oid")
            if ("main-after-merge", short, n) not in seen and merge:
                run, job = tests_job(args.repo, merge, "push")
                if run:
                    line = {"kind": "main-after-merge", "repo": short, "pr": n, "merge_commit": merge, "run": run["id"], "tests_conclusion": job["conclusion"] if job else "skipped",
                            "run_conclusion": run.get("conclusion")}
                    open(args.out, "a").write(json.dumps(line, sort_keys=True) + "\n")
                    print("pr-gate-time: #%d main run %s, tests %s" % (n, line["run_conclusion"], line["tests_conclusion"]))
        except (RuntimeError, KeyError, ValueError) as e:
            print("pr-gate-time: #%d skipped: %s" % (n, e), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
