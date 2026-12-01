#!/usr/bin/env python3
"""Append the WHOLE line for the climb's head to notes.md (coordinator, 05:54Z: after every kept step).

    python3 .hill-climb/mac-tests/whole.py            # dispatch one plain run of HEAD (no pair pools) and wait for it
    python3 .hill-climb/mac-tests/whole.py RUN_ID     # use a run already made of HEAD's tree

Line: WHOLE <utc>Z head=<sha> wall=<s> cpu=<s> tests=<n> run=<id>
wall is the mise-tests job, started_at to completed_at; cpu the pool cpu-s (sum of the per-command cpu); tests every "Ran N" in the job.
The run is plain: the check's pair pools are switched off, so wall is the real job's.
"""
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
src = (HERE / "check/gh_score.py").read_text().replace("\nmain()\n", "\n")
g = {"__file__": str(HERE / "check/gh_score.py")}
exec(src, g)
sh, REPO = g["sh"], g["REPO"]
root = g["root"]()
head = sh("git", "rev-parse", "HEAD", cwd=root).stdout.strip()

if len(sys.argv) > 1:
    run_id = sys.argv[1]
else:
    g["add_pairs"] = lambda new, *a: new
    if sh("git", "status", "--porcelain", "--", ".", ":!.hill-climb", cwd=root).stdout.strip():
        sys.exit("the tree has changes outside .hill-climb: WHOLE measures the head, commit or undo them first")
    c = g["snapshot"](root)
    p = sh("git", "push", "-q", "-f", "origin", c + ":refs/heads/mac-whole-b", cwd=root)
    if p.returncode:
        sys.exit("push failed: " + p.stderr)
    sh("gh", "workflow", "run", "ci.yml", "-R", REPO, "--ref", "mac-whole-b")
    run_id = None
    for _ in range(30):
        rs = json.loads(sh("gh", "run", "list", "-R", REPO, "-b", "mac-whole-b", "-L", "5", "--json", "databaseId,headSha").stdout or "[]")
        ids = [r["databaseId"] for r in rs if r["headSha"] == c]
        if ids:
            run_id = str(ids[0])
            break
        time.sleep(3)
    if not run_id:
        sys.exit("no run appeared")
    print("run", run_id, flush=True)

subprocess.run(["gh", "run", "watch", run_id, "-R", REPO, "--interval", "60"], capture_output=True)
job = next(j for j in json.loads(sh("gh", "run", "view", run_id, "-R", REPO, "--json", "jobs").stdout)["jobs"] if j["name"] == "mise-tests")
text = g["logtext"](job["databaseId"])
if job["conclusion"] != "success":
    sys.exit("run %s ended %s: no WHOLE line" % (run_id, job["conclusion"]))
wall = g["secs"](job)
cpu = sum(int(x) for x in re.findall(r"\(exit -?\d+, \d+ s, cpu (\d+) s\)", text))
tests = sum(int(x) for x in re.findall(r"^[0-9T:.Z-]* ?Ran (\d+) tests? in", text, re.M))
now = datetime.now(timezone.utc).strftime("%H:%M")
line = "WHOLE %sZ head=%s wall=%.0f cpu=%d tests=%d run=%s" % (now, head[:8], wall, cpu, tests, run_id)
with open(HERE / "notes.md", "a") as f:
    f.write(line + "\n")
print(line)
