#!/usr/bin/env python3
"""Read the live state of every pull request a set of cut chunk files names, once each, within a cap on GitHub calls. Read-only.

Usage: live_state.py CHUNKS_DIR --out FILE.tsv [--max-calls 25] [--default-owner OWNER] [--gh COMMAND]
Looks in every `*.md` file of CHUNKS_DIR (the folder `auditing-dropped-asks/scripts/cut_window.py` wrote) for a pull request named as
`https://github.com/OWNER/REPO/pull/N` or, only when `--default-owner OWNER` is given, as `OWNER/REPO#N` or `REPO#N`. Each distinct pull request is read once with
`gh pr view URL --json state,headRefOid,mergedAt` (`--gh` names another command, for a test). At most `--max-calls` reads are made, first-found first, in the order of the chunk files' names; the
rest are listed as `not read`. A read that fails is listed as `unreadable` with the reason.
FILE.tsv has one line per pull request: repo, number, state, head commit, merged time, the time of the read, note. Prints how many were read, not read and unreadable.
It prints no chunk text.
Exit codes: 0 done (a pull request that could not be read is a result, not an error); 2 bad input (no such folder, `gh` not found).
"""
import argparse
import datetime
import glob
import json
import os
import re
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
from logged import logged  # noqa: E402

NAME = r"[A-Za-z0-9_.-]+"
URL = re.compile(rf"https://github\.com/({NAME})/({NAME})/pull/(\d+)")
SHORT = re.compile(rf"(?<![\w/.-])({NAME})/({NAME})#(\d+)\b")
BARE = re.compile(rf"(?<![\w/.#-])({NAME})#(\d+)\b")


def named(chunks_dir, default_owner):
    found = {}
    for path in sorted(glob.glob(os.path.join(chunks_dir, "*.md"))):
        text = open(path, encoding="utf-8").read()
        hits = [(m.start(), m.groups()) for m in URL.finditer(text)]
        if default_owner:
            hits += [(m.start(), m.groups()) for m in SHORT.finditer(text) if m.group(1) == default_owner]
            hits += [(m.start(), (default_owner, *m.groups())) for m in BARE.finditer(text)]
        for _, (owner, repo, number) in sorted(hits):
            found.setdefault((owner, repo, int(number)), None)
    return list(found)


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read(gh, owner, repo, number):
    r = subprocess.run([gh, "pr", "view", f"https://github.com/{owner}/{repo}/pull/{number}", "--json", "state,headRefOid,mergedAt"], capture_output=True, text=True)
    at = now()
    try:
        d = json.loads(r.stdout)
        return [d["state"], d["headRefOid"], d.get("mergedAt") or "", at, ""]
    except (ValueError, KeyError):
        return ["", "", "", at, "unreadable: " + " ".join((r.stderr or r.stdout).split())[:120]]


def cli(argv, stats):
    ap = argparse.ArgumentParser(prog="live_state.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("chunks_dir")
    ap.add_argument("--out", required=True)
    ap.add_argument("--max-calls", type=int, default=25)
    ap.add_argument("--default-owner")
    ap.add_argument("--gh", default="gh")
    a = ap.parse_args(argv)
    stats["folder"] = os.path.dirname(os.path.abspath(a.out))
    gh = shutil.which(a.gh) if os.sep not in a.gh else (a.gh if os.access(a.gh, os.X_OK) else None)
    if not os.path.isdir(a.chunks_dir) or not gh:
        stats["reason"] = "no folder" if gh else "no gh"
        print("live_state.py: " + (f"no such folder: {a.chunks_dir}" if gh else f"no `{a.gh}` command on the search path"), file=sys.stderr)
        return 2
    prs, tally = named(a.chunks_dir, a.default_owner), {"read": 0, "not read": 0, "unreadable": 0}
    with open(a.out, "w", encoding="utf-8") as f:
        f.write("repo\tnumber\tstate\thead\tmerged_at\tread_at\tnote\n")
        for i, (owner, repo, number) in enumerate(prs):
            if i >= a.max_calls:
                row, key = ["", "", "", "", f"not read: the cap of {a.max_calls} GitHub calls was reached"], "not read"
            else:
                row = read(gh, owner, repo, number)
                key = "unreadable" if row[4] else "read"
            tally[key] += 1
            f.write("\t".join([f"{owner}/{repo}", str(number), *row]) + "\n")
    stats.update(prs=len(prs), **{k.replace(" ", "_"): v for k, v in tally.items()})
    print(f"live state: {len(prs)} pull requests named; read {tally['read']}, not read {tally['not read']}, unreadable {tally['unreadable']}")
    return 0


if __name__ == "__main__":
    sys.exit(logged("live_state.py", "live-state", cli, sys.argv[1:]))
