#!/usr/bin/env python3
"""Turn one finished CI run into one JSON line for scripts/ci-runs.jsonl, the log the CI-time climb reads.

usage: scripts/ci-run-record.py RUN_ID [--repo OWNER/NAME] [--lever TEXT] [--effect TEXT] [--append]     prints the line; --append adds it to scripts/ci-runs.jsonl
--lever names the climb lever (commit and target) the run measures; --effect states the measured change in full_suite_wall, unit CPU and the target stage. Both are null when not given.

Reads the jobs API (per-job and per-step seconds, queue seconds) and the run log (`gh run view RUN_ID --log`): the `full-suite wall time:` line,
ci-par's `unit-cpu total:` line (Sigma unit CPU, machine busy CPU, coverage, utilisation), its `ci-par:` line, the macOS pool line, hw.ncpu and the
per-suite ran/skipped counts,
and each unit's CPU, wall and CPU-to-wall ratio (the 25 heaviest of both tables) with the longest unit by wall. A number the log does not hold is null, never zero.
"""
import json
import os
import re
import subprocess
import sys
from datetime import datetime

LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ci-runs.jsonl")


def secs(a, b):
    if not a or not b:
        return None
    f = "%Y-%m-%dT%H:%M:%SZ"
    d = int((datetime.strptime(b, f) - datetime.strptime(a, f)).total_seconds())
    return d if d >= 0 else None   # a skipped job's timestamps can be out of order by a second: not a duration


def jobs_record(api):
    """{job name: {"queued", "secs", "steps": {step: secs}}} from the jobs API answer."""
    out = {}
    for j in api.get("jobs", []):
        out[j["name"]] = {"conclusion": j.get("conclusion"), "queued": secs(j.get("created_at"), j.get("started_at")),
                          "secs": secs(j.get("started_at"), j.get("completed_at")),
                          # a job cancelled with no step and no runner never ran: an infra stall, not a suite result (plan owner decision 1)
                          "no_runner": j.get("conclusion") == "cancelled" and not j.get("steps") and not j.get("runner_name"),
                          "steps": {s["name"]: secs(s.get("started_at"), s.get("completed_at")) for s in j.get("steps", [])}}
    return out


def log_record(text):
    """What the run log says, each field null when its line is absent."""
    def find(pattern, cast=float):
        m = re.search(pattern, text, re.M)
        return cast(m.group(1)) if m else None
    rec = {
        "full_suite_wall": find(r"^(?:\S+\t.*?\t)?(?:﻿)?(?:\S+Z )?full-suite wall time: (\d+) s", int),
        "last_job_end": find(r"last suite job ended: (\d+) s after the run started", int),
        "ci_par_wall": find(r"ci-par: \d+ suites .*?wall ([\d.]+)s"),
        "sigma_unit_cpu": find(r"unit-cpu total: (\d+) cpu-s"),
        "busy_cpu": find(r"unit-cpu total: .*?machine busy (\d+) cpu-s"),
        "coverage_pct": find(r"unit-cpu total: .*?coverage (\d+)%"),
        "utilisation_pct": find(r"unit-cpu total: .*?utilisation (\d+)%"),
        "macos_ncpu": find(r"macos hw\.ncpu=(\d+)", int),
        "macos_pool_wall": find(r"--- \d+ commands, \d+ at a time, (\d+) s wall"),
        "macos_pool_cpu": find(r"--- \d+ commands, \d+ at a time, \d+ s wall, (\d+) cpu-s"),
    }
    every = unit_rows(text)
    # null, not an empty list, when the log holds no table. The longest unit is read from every row, not the top 25 by CPU: a wait-bound unit has little CPU.
    rec["longest_unit"] = max(every, key=lambda u: u["wall"]) if every else None
    rec["units"] = unit_rows_kept(every) or None
    counts = re.findall(r"^(?:\S+\t.*?\t)?(?:﻿)?(?:\S+Z )?  (\S+): (\d+) ran, (\d+) skipped$", text, re.M)
    rec["ran"] = sum(int(r) for _, r, _ in counts) if counts else None
    rec["skipped"] = sum(int(s) for _, _, s in counts) if counts else None
    return rec


UNIT_ROW = re.compile(r"^(?:\S+\t.*?\t)?(?:\ufeff)?(?:\S+Z )? +(\d+\.\d) +(\d+\.\d) +(\d+\.\d\d)  (\S.*?)\s*$")
MAC_ROW = re.compile(r"^(?:\S+\t.*?\t)?(?:\ufeff)?(?:\S+Z )? *(\d+) s  cpu +(\d+|\?)  exit (\d+)  (\S.*?)\s*$")


def unit_rows_kept(rows, keep=25, keep_wall=10):
    """The log keeps the `keep` units with most CPU and the `keep_wall` with most wall (a long, idle unit is not heavy on CPU), the CPU ones first."""
    by_cpu = rows[:keep]
    seen = {(r["platform"], r["name"]) for r in by_cpu}
    return by_cpu + [r for r in sorted(rows, key=lambda r: r["wall"], reverse=True)[:keep_wall] if (r["platform"], r["name"]) not in seen]


def unit_rows(text, keep=None):
    """Every unit of ci-par's `unit-cpu` table (Linux: cpu, wall, cpu/wall, name) and of the macOS pool's table (wall, cpu), by CPU, at most `keep`
    of them when given: {"platform", "name", "cpu", "wall", "ratio"}. A row that does not match is left out; none is made up."""
    rows = []
    for line in text.splitlines():
        m = UNIT_ROW.match(line)
        if m:
            rows.append({"platform": "linux", "name": m.group(4), "cpu": float(m.group(1)), "wall": float(m.group(2)), "ratio": float(m.group(3))})
            continue
        m = MAC_ROW.match(line)
        if m:
            cpu, wall = (None if m.group(2) == "?" else float(m.group(2))), float(m.group(1))
            rows.append({"platform": "macos", "name": m.group(4), "cpu": cpu, "wall": wall, "ratio": round(cpu / wall, 2) if cpu is not None and wall else None})
    return sorted(rows, key=lambda r: r["cpu"] or 0, reverse=True)[:keep]


def build(run_id, api_run, api_jobs, log):
    return {"run_id": int(run_id), "event": api_run.get("event"), "branch": api_run.get("head_branch"), "sha": api_run.get("head_sha"),
            "conclusion": api_run.get("conclusion"), "started": api_run.get("run_started_at"), **log_record(log), "jobs": jobs_record(api_jobs)}


def gh(*args):
    return subprocess.run(["gh", *args], capture_output=True, text=True, check=True).stdout


def run_log(run_id, repo, api_jobs):
    """The run's log text, one job at a time: `gh run view --log` refuses the whole run when one job (a cancelled one that never got a runner)
    has no log. A job whose log cannot be read is left out, never made up."""
    parts = []
    for j in api_jobs.get("jobs", []):
        if not j.get("steps"):
            continue
        try:
            parts.append(gh("api", "--allow-escape-sequences", f"repos/{repo}/actions/jobs/{j['id']}/logs"))
        except subprocess.CalledProcessError:
            continue
    return "\n".join(parts)


def main(argv):
    if not argv or not argv[0].isdigit():
        print(__doc__.split("\n")[0] + "\n" + "usage: ci-run-record.py RUN_ID [--repo OWNER/NAME] [--lever TEXT] [--effect TEXT] [--append]", file=sys.stderr)
        return 2
    run_id = argv[0]
    repo = argv[argv.index("--repo") + 1] if "--repo" in argv else "cartwmic/dotfiles"
    api_jobs = json.loads(gh("api", f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100"))
    rec = build(run_id, json.loads(gh("api", f"repos/{repo}/actions/runs/{run_id}")), api_jobs, run_log(run_id, repo, api_jobs))
    rec["lever"] = argv[argv.index("--lever") + 1] if "--lever" in argv else None
    rec["effect"] = argv[argv.index("--effect") + 1] if "--effect" in argv else None
    line = json.dumps(rec, sort_keys=True)
    print(line)
    if "--append" in argv:
        with open(LOG, "a") as f:
            f.write(line + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
