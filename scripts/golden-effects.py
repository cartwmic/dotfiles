#!/usr/bin/env python3
"""Compare a golden-effects capture with the locked golden (tests/support/golden_effects.py records; this compares).

usage: scripts/golden-effects.py merge CAPTURE_DIR GOLDEN_DIR    write the capture as the golden (one sorted file per family)
       scripts/golden-effects.py check CAPTURE_DIR GOLDEN_DIR    exit 0 only when every record is byte for byte the golden one
       scripts/golden-effects.py refresh                         set the checksums of the checkout files that work-mac.jsonl holds copies of,
                                                                 in the checkout you are in
Prints GOLDEN ok families=... records=N, or GOLDEN DIFF with the first differing records (field by field).

`refresh` also settles a merge conflict in work-mac.jsonl: settle the other conflicts first, then run it before the merge commit. It joins
both sides piece by piece, sets the checksums from the checkout and stages the file. It sets nothing but checksums. A result or a short
plain-text source that both sides changed, or anything in the file that does not match the checkout, stops it with exit 1: it names each
one and leaves the file as it was.
"""
import json
import subprocess
import sys
from pathlib import Path

WORK_MAC = "tests/golden-effects/work-mac.jsonl"


def load(capture):
    by = {}
    for f in sorted(Path(capture).glob("*.jsonl")):
        fam = f.name.split(".")[0]
        for line in f.read_text().splitlines():
            rec = json.loads(line)
            by.setdefault(fam, []).append(rec)
    return {fam: sorted(recs, key=lambda r: (r["test"], r["n"])) for fam, recs in by.items()}


def dump(recs):
    return "".join(json.dumps(r, sort_keys=True) + "\n" for r in recs)


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, stdout=subprocess.PIPE, text=True, encoding="utf-8").stdout


def refresh():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests/support"))
    from golden_sources import check_records, join

    root = Path(git(".", "rev-parse", "--show-toplevel").rstrip("\n"))

    def stop(why, names):
        sys.exit("GOLDEN not refreshed, %s:\n%s" % (why, "\n".join("  " + name for name in names)))

    records = lambda text: [json.loads(line) for line in text.splitlines()]
    conflicts = set(git(root, "diff", "--name-only", "--diff-filter=U", "-z").split("\0")) - {""}
    merging, taken = WORK_MAC in conflicts, []
    if conflicts - {WORK_MAC}:
        stop("settle the conflicts in these files and `git add` them first", sorted(conflicts - {WORK_MAC}))
    if merging:
        got, clashes, taken = join(*(records(git(root, "show", ":%d:%s" % (stage, WORK_MAC))) for stage in (1, 2, 3)))
        if clashes:
            stop("both sides changed these, so a person has to choose", clashes)
    else:
        got = records((root / WORK_MAC).read_text(encoding="utf-8"))
    _checked, failures = check_records(root, got, refresh=True)
    if failures:
        stop("these differ from the checkout in more than a checksum", failures)
    (root / WORK_MAC).write_text(dump(got), encoding="utf-8")
    if merging:
        git(root, "add", "--", WORK_MAC)
    for name in taken:
        print("from one side, not a checksum: " + name)
    print("GOLDEN refreshed records=%d%s" % (len(got), ", conflict settled and staged" if merging else "; `git add` it if it changed"))


def main():
    if sys.argv[1:] == ["refresh"]:
        return refresh()
    cmd, capture, golden = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])
    got = load(capture)
    if cmd == "merge":
        golden.mkdir(parents=True, exist_ok=True)
        for fam, recs in got.items():
            (golden / ("%s.jsonl" % fam)).write_text(dump(recs))
        print("GOLDEN written families=%s records=%d" % (",".join(sorted(got)), sum(map(len, got.values()))))
        return
    want = {f.stem: [json.loads(l) for l in f.read_text().splitlines()] for f in sorted(golden.glob("*.jsonl"))}
    bad = 0
    for fam in sorted(set(want) | set(got)):
        w = {(r["test"], r["n"]): r for r in want.get(fam, [])}
        g = {(r["test"], r["n"]): r for r in got.get(fam, [])}
        for k in sorted(set(w) | set(g)):
            if w.get(k) == g.get(k):
                continue
            bad += 1
            if bad <= 8:
                if k not in g or k not in w:
                    print("GOLDEN DIFF %s %s #%d: %s" % (fam, k[0], k[1], "missing from the capture" if k not in g else "not in the golden"))
                    continue
                for field in sorted(set(w[k]) | set(g[k])):
                    if w[k].get(field) != g[k].get(field) and isinstance(w[k].get(field), list) and isinstance(g[k].get(field), list):
                        a, b = w[k][field], g[k][field]
                        i = next((i for i in range(min(len(a), len(b))) if a[i] != b[i]), min(len(a), len(b)))
                        print("GOLDEN DIFF %s %s #%d field %s item %d (of %d/%d):\n  golden:  %s\n  capture: %s" % (fam, k[0], k[1], field, i, len(a), len(b),
                              json.dumps(a[i] if i < len(a) else None)[:600], json.dumps(b[i] if i < len(b) else None)[:600]))
                    elif w[k].get(field) != g[k].get(field):
                        a, b = json.dumps(w[k].get(field)), json.dumps(g[k].get(field))
                        i = next((i for i in range(min(len(a), len(b))) if a[i] != b[i]), min(len(a), len(b)))
                        print("GOLDEN DIFF %s %s #%d field %s at char %d:\n  golden:  ...%s\n  capture: ...%s" % (fam, k[0], k[1], field, i, a[max(0, i - 150):i + 300], b[max(0, i - 150):i + 300]))
    n = sum(map(len, want.values()))
    if bad:
        print("GOLDEN DIFF records=%d of %d differ" % (bad, n))
        sys.exit(1)
    print("GOLDEN ok families=%s records=%d" % (",".join(sorted(want)), n))


main()
