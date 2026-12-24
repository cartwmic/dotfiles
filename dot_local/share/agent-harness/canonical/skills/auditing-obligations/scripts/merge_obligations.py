#!/usr/bin/env python3
"""Merge the rows the extraction workers wrote into one OBLIGATIONS.tsv, with an id on every row. No judgment.

Usage: merge_obligations.py WORKER_FILE [WORKER_FILE ...] --out OBLIGATIONS.tsv [--prefix O]
Each WORKER_FILE is a TSV with the columns of references/obligations.md; its `id` cells may be empty (a worker does not know the others' numbers).
Rows are kept in the order of the files and of the lines; an empty or a repeated id is replaced by the next free `<prefix><n>` (a worker's own unique ids are kept).
A row that repeats an earlier one in source, ref, time, words and target (the same message quoted twice) is dropped, and the count of dropped rows is printed. Every row is checked against the
schema; one that fails stops the merge, and nothing is written (exit 1, one line per problem).
Exit codes: 0 merged; 1 a row breaks the schema; 2 bad input, an unreadable file or no rows.
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
from logged import logged  # noqa: E402
import obligations  # noqa: E402


def cli(argv, stats):
    ap = argparse.ArgumentParser(prog="merge_obligations.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="+")
    ap.add_argument("--out", required=True)
    ap.add_argument("--prefix", default="O")
    a = ap.parse_args(argv)
    merged, problems = [], []
    try:
        for path in a.files:
            rows, p = obligations.read_table(path, obligations.COLUMNS)
            problems += p
            merged += rows
    except OSError as e:
        stats["reason"] = "unreadable file"
        print(f"merge_obligations.py: {e}", file=sys.stderr)
        return 2
    if not merged and not problems:
        stats["reason"] = "no rows"
        print("merge_obligations.py: the worker files hold no rows", file=sys.stderr)
        return 2
    taken = {r["id"] for r in merged if r["id"]}
    used, seen_content, out, dropped, n = set(), set(), [], 0, 0
    for r in merged:
        key = (r["source"], r["ref"], r["time"], r["words"], r["target"])
        if key in seen_content:
            dropped += 1
            continue
        seen_content.add(key)
        if not r["id"] or r["id"] in used:
            while True:
                n += 1
                if f"{a.prefix}{n}" not in taken and f"{a.prefix}{n}" not in used:
                    break
            r["id"] = f"{a.prefix}{n}"
        used.add(r["id"])
        out.append(r)
    tmp = a.out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\t".join(obligations.COLUMNS) + "\n" + "".join("\t".join(r[c] for c in obligations.COLUMNS) + "\n" for r in out))
    _, checked = obligations.load_obligations(tmp)
    problems += checked
    stats.update(rows=len(out), dropped_duplicates=dropped, problems=len(problems))
    if problems:
        os.remove(tmp)
        print("\n".join(problems))
        return 1
    os.replace(tmp, a.out)
    print(f"merged {len(out)} obligations into {a.out} ({dropped} repeated rows dropped)")
    return 0


if __name__ == "__main__":
    sys.exit(logged("merge_obligations.py", "merge-obligations", cli, sys.argv[1:]))
