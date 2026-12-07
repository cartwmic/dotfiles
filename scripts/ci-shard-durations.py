#!/usr/bin/env python3
"""Refresh scripts/ci-shard-durations.json, the seconds of each unit that scripts/ci-par.py deals the CI shards from (longest first).

usage: ci-shard-durations.py [--out FILE] (--run RUN_ID [--run RUN_ID]... [--repo OWNER/NAME] | --from DIR [--from DIR]...)

Reads the report.json of each shard (DIR/shard-K/report.json, the artifacts `shard-K` of a full run of the `tests` shards: `gh run download` for --run) and writes
one JSON object, unit key -> seconds, the format kgate-split's durations file has. With several runs a unit's seconds are the mean over the runs that have it (one
run's time depends on what else the runner was doing). The file is a hint for balancing: a unit missing from it counts as the median, so a stale or empty file
costs time, never a suite. Refresh it after a suite is added, split or slow.
"""
import argparse
import glob
import importlib.util
import json
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT = os.path.join(HERE, "ci-shard-durations.json")


def current_units():
    """The unit keys of this checkout's scripts/ci-linux.sh (what scripts/check-shards.py expects), so a unit that no longer exists is left out."""
    spec = importlib.util.spec_from_file_location("check_shards", os.path.join(HERE, "check-shards.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    with open(os.path.join(HERE, "ci-linux.sh")) as f:
        return {u["key"] for u in mod.expected_units(f.read(), os.path.dirname(HERE))}


def merge(folders):
    """{unit key: mean seconds over the folders that have it}, longest first, from every DIR/shard-*/report.json of `folders`; raise ValueError if one has none."""
    seen = {}
    for folder in folders:
        paths = sorted(glob.glob(os.path.join(folder, "shard-*", "report.json")))
        if not paths:
            raise ValueError(f"no shard-*/report.json under {folder}")
        run = {}
        for path in paths:
            with open(path) as f:
                for key, secs in json.load(f)["secs"].items():
                    run[key] = max(run.get(key, 0), secs)
        for key, secs in run.items():
            seen.setdefault(key, []).append(secs)
    out = {key: sum(v) / len(v) for key, v in seen.items()}
    return dict(sorted(out.items(), key=lambda kv: (-kv[1], kv[0])))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", default=DEFAULT)
    ap.add_argument("--run", action="append", default=[], help="a workflow run id whose shard-* artifacts to download with gh (repeatable)")
    ap.add_argument("--repo", default="cartwmic/dotfiles")
    ap.add_argument("--from", dest="folders", action="append", default=[], help="a folder that already holds shard-K/report.json (repeatable)")
    args = ap.parse_args()
    if bool(args.run) == bool(args.folders):
        ap.error("give --run (one or more) or --from (one or more)")
    with tempfile.TemporaryDirectory() as tmp:
        folders = list(args.folders)
        for run_id in args.run:
            folder = os.path.join(tmp, run_id)
            subprocess.run(["gh", "run", "download", run_id, "-R", args.repo, "--pattern", "shard-*", "-D", folder], check=True)
            folders.append(folder)
        durations = merge(folders)
    keep = current_units()
    dropped = sorted(set(durations) - keep)
    durations = {k: v for k, v in durations.items() if k in keep}
    if dropped:
        print(f"left out {len(dropped)} unit(s) ci-linux.sh no longer has: " + ", ".join(dropped))
    with open(args.out, "w") as f:
        json.dump({k: round(v, 1) for k, v in durations.items()}, f, indent=1)
        f.write("\n")
    print(f"{args.out}: {len(durations)} units, longest {next(iter(durations))} {max(durations.values()):.0f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
