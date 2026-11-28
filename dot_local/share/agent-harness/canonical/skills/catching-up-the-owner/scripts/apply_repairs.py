#!/usr/bin/env python3
"""Apply a reader's repairs to a page, each given as exact old and new words.

Usage: apply_repairs.py PAGE.md REPAIRS.json [REPAIRS.json ...]
A repairs file is a JSON list of `{"old": "<words now on the page>", "new": "<words to put there>"}`. The repairs are applied in order, files in the order
given. Each `old` must be found exactly once in the page as it stands when that repair comes; if one is not found, or is found more than once, nothing is written,
every failing repair is named, and the exit code is 1. A reader whose repair overlaps an earlier one fails here, and the page's writer settles it.
Exit codes: 0 every repair applied and the page written; 1 at least one repair did not match exactly once (page unchanged); 2 bad input (unreadable file or list).
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
from logged import logged  # noqa: E402


def cli(argv, stats):
    ap = argparse.ArgumentParser(prog="apply_repairs.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("page")
    ap.add_argument("repairs", nargs="+")
    a = ap.parse_args(argv)
    stats["folder"] = os.path.dirname(os.path.abspath(a.page))
    try:
        text = open(a.page, encoding="utf-8").read()
        pairs = []
        for path in a.repairs:
            for r in json.load(open(path, encoding="utf-8")):
                if not (isinstance(r.get("old"), str) and r["old"] and isinstance(r.get("new"), str)):
                    raise ValueError(f"{path}: each repair needs a non-empty string `old` and a string `new`")
                pairs.append((path, r["old"], r["new"]))
    except (OSError, ValueError, AttributeError, TypeError) as e:
        stats["reason"] = "unreadable input"
        print(f"apply_repairs.py: {e}", file=sys.stderr)
        return 2
    failed = 0
    for path, old, new in pairs:
        seen = text.count(old)
        if seen != 1:
            failed += 1
            print(f"FAIL {path}: the old words are found {seen} times, not once: {old[:60]!r}")
        else:
            text = text.replace(old, new)
    stats.update(repairs=len(pairs), failed=failed)
    if failed:
        print(f"apply_repairs: {failed} of {len(pairs)} repairs did not match exactly once; the page is unchanged")
        return 1
    with open(a.page, "w", encoding="utf-8") as f:
        f.write(text)
    print(f"apply_repairs: applied {len(pairs)} repairs")
    return 0


if __name__ == "__main__":
    sys.exit(logged("apply_repairs.py", "apply-repairs", cli, sys.argv[1:]))
