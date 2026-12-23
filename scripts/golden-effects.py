#!/usr/bin/env python3
"""Compare a golden-effects capture with the locked golden (tests/support/golden_effects.py records; this compares).

usage: scripts/golden-effects.py merge CAPTURE_DIR GOLDEN_DIR    write the capture as the golden (one sorted file per family)
       scripts/golden-effects.py check CAPTURE_DIR GOLDEN_DIR    exit 0 only when every record is byte for byte the golden one
Prints GOLDEN ok families=... records=N, or GOLDEN DIFF with the first differing records (field by field).
"""
import json
import sys
from pathlib import Path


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


def main():
    cmd, capture, golden = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])
    got = load(capture)
    if cmd == "merge":
        golden.mkdir(parents=True, exist_ok=True)
        for fam, recs in got.items():
            (golden / ("%s.jsonl" % fam)).write_text(dump(recs))
        print("GOLDEN written families=%s records=%d" % (",".join(sorted(got)), sum(map(len, got.values()))))
        return
    want = {f.stem: [json.loads(l) for l in f.read_text().splitlines()] for f in sorted(golden.glob("*.jsonl"))}
    bad, named = 0, set()
    for fam in sorted(set(want) | set(got)):
        w = {(r["test"], r["n"]): r for r in want.get(fam, [])}
        g = {(r["test"], r["n"]): r for r in got.get(fam, [])}
        for k in sorted(set(w) | set(g)):
            if w.get(k) == g.get(k):
                continue
            bad += 1
            if k in g and k in w:  # each file is named once, also when the details below have stopped
                listed, changed = ({f[0] for f in r[k].get("files") or []} for r in (w, g))
                named |= {"The record lists a file this run did not change: %s. Record it again with `scripts/golden-effects.py`." % p for p in listed - changed}
                named |= {"This run changed a file the record does not list: %s." % p for p in changed - listed}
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
        for message in sorted(named):
            print(message)
        print("GOLDEN DIFF records=%d of %d differ" % (bad, n))
        sys.exit(1)
    print("GOLDEN ok families=%s records=%d" % (",".join(sorted(want)), n))


main()
