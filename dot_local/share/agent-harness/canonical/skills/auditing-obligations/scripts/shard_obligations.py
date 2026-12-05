#!/usr/bin/env python3
"""Split OBLIGATIONS.tsv into disjoint slices by shared `target`, one slice per cheap read-only worker. No judgment, no randomness.

Usage: shard_obligations.py OBLIGATIONS.tsv --out SHARD_DIR [--max-rows 20]
       shard_obligations.py OBLIGATIONS.tsv --verify SHARD_DIR
Rows whose `target` is the same (compared with case folded and spaces collapsed) always land in the same slice, so one worker reads one target's live state once and
no two workers probe the same thing. Whole targets are packed first-fit, largest first (ties by target text), into slices of at most --max-rows rows (default 20); a target with
more rows than that stays whole in a slice of its own (marked `oversize` in SHARDS.tsv): splitting it would make two workers probe one target. Rows keep their register order inside a slice.
Writes into SHARD_DIR, first removing the files an earlier run left there:
  shard-NNN.tsv   the register's header and the rows of one slice
  SHARDS.tsv      shard, rows, targets (distinct, joined with ` | `), flag (oversize or empty)
--verify checks that the slices in SHARD_DIR hold every register row exactly once and no row twice, and that no target is split across slices (exit 1 and one line per fault).
Exit codes: 0 done (or verified); 1 --verify found a fault; 2 bad input, an invalid register or an unreadable folder.
"""
import argparse
import glob
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
from logged import logged  # noqa: E402
import obligations  # noqa: E402


def key(target):
    return " ".join(target.lower().split())


def plan(rows, max_rows):
    """Return a list of slices, each a list of rows. Pure and deterministic: the same register gives the same slices."""
    groups = {}
    for r in rows:
        groups.setdefault(key(r["target"]), []).append(r)
    order = sorted(groups, key=lambda k: (-len(groups[k]), k))
    slices = []  # each: [row count, [target keys]]
    for k in order:
        n = len(groups[k])
        for s in slices:
            if s[0] + n <= max_rows:
                s[0] += n
                s[1].append(k)
                break
        else:
            slices.append([n, [k]])
    index = {r["id"]: i for i, r in enumerate(rows)}
    out = []
    for _, keys in slices:
        members = [r for k in keys for r in groups[k]]
        out.append(sorted(members, key=lambda r: index[r["id"]]))
    return out


def write_table(path, rows):
    with open(path, "w", encoding="utf-8") as f:
        f.write("\t".join(obligations.COLUMNS) + "\n" + "".join("\t".join(r[c] for c in obligations.COLUMNS) + "\n" for r in rows))


def verify(rows, folder):
    problems, seen, home = [], {}, {}
    files = sorted(glob.glob(os.path.join(folder, "shard-*.tsv")))
    if not files:
        return [f"{folder}: no shard-NNN.tsv files"]
    for p in files:
        shard_rows, issues = obligations.read_table(p, obligations.COLUMNS)
        problems += issues
        for r in shard_rows:
            if r["id"] in seen:
                problems.append(f"{r['id']}: in {os.path.basename(seen[r['id']])} and {os.path.basename(p)}")
            seen[r["id"]] = p
            home.setdefault(key(r["target"]), set()).add(os.path.basename(p))
    ids = {r["id"] for r in rows}
    problems += [f"{i}: in the register and in no slice" for i in sorted(ids - set(seen))]
    problems += [f"{i}: in a slice and not in the register" for i in sorted(set(seen) - ids)]
    problems += [f"target {t!r} is split across {', '.join(sorted(f))}" for t, f in sorted(home.items()) if len(f) > 1]
    return problems


def cli(argv, stats):
    ap = argparse.ArgumentParser(prog="shard_obligations.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("register")
    ap.add_argument("--out")
    ap.add_argument("--verify", metavar="SHARD_DIR")
    ap.add_argument("--max-rows", type=int, default=20)
    a = ap.parse_args(argv)
    if bool(a.out) == bool(a.verify) or a.max_rows < 1:
        stats["reason"] = "bad usage"
        print("shard_obligations.py: give exactly one of --out and --verify, and --max-rows of at least 1", file=sys.stderr)
        return 2
    try:
        rows, problems = obligations.load_obligations(a.register)
    except OSError as e:
        stats["reason"] = "unreadable file"
        print(f"shard_obligations.py: {e}", file=sys.stderr)
        return 2
    if problems:
        stats["reason"] = "register breaks the schema"
        print("shard_obligations.py: the register breaks the schema:\n" + "\n".join(problems[:10]), file=sys.stderr)
        return 2
    stats["rows"] = len(rows)
    if a.verify:
        if not os.path.isdir(a.verify):
            stats["reason"] = "no such folder"
            print(f"shard_obligations.py: {a.verify} is not a folder", file=sys.stderr)
            return 2
        found = verify(rows, a.verify)
        stats["problems"] = len(found)
        if found:
            print("\n".join(found))
            return 1
        print(f"verified: {len(rows)} obligations, each in exactly one slice, no target split")
        return 0
    os.makedirs(a.out, exist_ok=True)
    for name in os.listdir(a.out):
        if re.fullmatch(r"shard-\d{3,}\.tsv|SHARDS\.tsv", name):
            os.remove(os.path.join(a.out, name))
    slices = plan(rows, a.max_rows)
    index = ["shard\trows\ttargets\tflag"]
    for n, members in enumerate(slices, 1):
        write_table(os.path.join(a.out, f"shard-{n:03d}.tsv"), members)
        targets = list(dict.fromkeys(" ".join(r["target"].split()) for r in members))
        index.append(f"shard-{n:03d}\t{len(members)}\t{' | '.join(targets)}\t{'oversize' if len(members) > a.max_rows else ''}")
    with open(os.path.join(a.out, "SHARDS.tsv"), "w", encoding="utf-8") as f:
        f.write("\n".join(index) + "\n")
    stats.update(shards=len(slices), largest=max(len(s) for s in slices), max_rows=a.max_rows)
    print(f"{len(rows)} obligations in {len(slices)} slices (largest {stats['largest']}, limit {a.max_rows}); index {os.path.join(a.out, 'SHARDS.tsv')}")
    return 0


if __name__ == "__main__":
    sys.exit(logged("shard_obligations.py", "shard-obligations", cli, sys.argv[1:]))
