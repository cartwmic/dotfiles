#!/usr/bin/env python3
"""Save the coordinator's ledger to a folder, with the time it was read. Read-only. No judgment.

Usage: ledger_dump.py LEDGER_DIR [--ledger COMMAND]
Reads the ledger (`COMMAND list asks|decisions|owed|grants --json`, default COMMAND `ledger`) and writes asks.json, decisions.json, owed.json, grants.json and READ-AT.txt
into LEDGER_DIR. ledger_window.py reads that folder. (This was the `dump` half of the auditing skill's ledger_join.py; that skill no longer uses the ledger.)
Exit codes: 0 saved; 2 bad input, or no ledger command to read, or a list that is not JSON.
"""
import argparse
import datetime
import json
import os
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
from logged import logged  # noqa: E402

KINDS = ("asks", "decisions", "owed", "grants")


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def dump(a, stats):
    command = shutil.which(a.ledger) if os.sep not in a.ledger else (a.ledger if os.access(a.ledger, os.X_OK) else None)
    if not command:
        stats["reason"] = "no ledger command"
        print(f"ledger_dump.py: no ledger command here ({a.ledger!r} is not on the search path). The page needs the coordinator's ledger rows; without it, say so on the page.", file=sys.stderr)
        return 2
    os.makedirs(a.ledger_dir, exist_ok=True)
    stamp, counts = now(), {}
    for kind in KINDS:
        r = subprocess.run([command, "list", kind, "--json"], capture_output=True, text=True)
        try:
            rows = json.loads(r.stdout)
            assert isinstance(rows, list)
        except (ValueError, AssertionError):
            stats["reason"] = f"ledger list {kind} gave no JSON list"
            print(f"ledger_dump.py: `{command} list {kind} --json` exited {r.returncode} and printed no JSON list: {(r.stderr or r.stdout)[:300]}", file=sys.stderr)
            return 2
        with open(os.path.join(a.ledger_dir, f"{kind}.json"), "w", encoding="utf-8") as f:
            json.dump(rows, f)
        counts[kind] = len(rows)
    with open(os.path.join(a.ledger_dir, "READ-AT.txt"), "w", encoding="utf-8") as f:
        f.write(stamp + "\n")
    stats.update(counts)
    print(f"ledger read at {stamp}: " + ", ".join(f"{k} {v}" for k, v in counts.items()))
    return 0


def cli(argv, stats):
    ap = argparse.ArgumentParser(prog="ledger_dump.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("ledger_dir")
    ap.add_argument("--ledger", default="ledger")
    return dump(ap.parse_args(argv), stats)


if __name__ == "__main__":
    sys.exit(logged("ledger_dump.py", "ledger-dump", cli, sys.argv[1:]))
