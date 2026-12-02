#!/usr/bin/env python3
"""Compare a golden-effects capture with the locked golden (tests/support/golden_effects.py records; this compares).

usage: scripts/golden-effects.py merge CAPTURE_DIR GOLDEN_DIR    write the capture as the golden (one sorted file per family)
       scripts/golden-effects.py check CAPTURE_DIR GOLDEN_DIR    exit 0 only when every record's effects equal the golden one's
Prints GOLDEN ok families=... records=N, or GOLDEN DIFF with the first differing records (field by field).

What must be equal (lead, 2026-12-02): every effect. Files written (path, mode, content), stdout, stderr, exit code, stdin, argv and env of
the run, and every call that writes: each git command that is not a read, and each line of a stub's call log that is not a chezmoi read,
in the same order. Read-only calls may change in number and argv: git rev-parse, symbolic-ref with one name, status, config reads,
log, show, cat-file, for-each-ref, show-ref, ls-remote, ls-files, merge-base, rev-list, describe, diff; chezmoi execute-template, cat, data,
dump-config, source-path, managed. They are dropped from both sides before the compare. launchctl and op calls are all compared.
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


GIT_GLOBAL_WITH_ARG = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}
GIT_READS = {"rev-parse", "status", "log", "show", "cat-file", "for-each-ref", "show-ref", "ls-remote", "ls-files", "merge-base", "rev-list",
             "describe", "diff"}
CHEZMOI_GLOBAL_WITH_ARG = {"--config", "-c", "--source", "-S", "--destination", "-D", "--config-format", "--cache", "--persistent-state",
                           "--working-tree", "-W", "--mode"}
CHEZMOI_READS = {"execute-template", "cat", "data", "dump-config", "source-path", "managed"}


def _verb(args, with_arg):
    """(subcommand, the words after it) of an argv without the program name: global options are skipped."""
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 1 if "=" in args[i] or args[i] not in with_arg else 2
    return (args[i], args[i + 1:]) if i < len(args) else (None, [])


def git_reads(argv):
    """True when a git argv (["git", ...]) only reads."""
    verb, rest = _verb(argv[1:], GIT_GLOBAL_WITH_ARG)
    if verb in GIT_READS:
        return not (verb == "diff" and any(a.startswith("--output") for a in rest))
    names = [a for a in rest if not a.startswith("-")]
    if verb == "symbolic-ref":
        return len(names) <= 1 and not any(a in ("-d", "--delete") for a in rest)
    if verb == "config":
        if any(a in ("--get", "--get-all", "--get-regexp", "-l", "--list", "--get-urlmatch") for a in rest):
            return True
        return len(names) == 1 and not any(a.startswith(("--unset", "--add", "--replace", "--rename", "--remove", "-e", "--edit")) for a in rest)
    return False


def chezmoi_reads(line):
    """True when a line of the chezmoi stub's log ("$*" of one call) is a read. A template's own newlines would split a call over lines,
    so a line whose verb is unknown counts as a write: it stays and is compared."""
    verb, _ = _verb(line.split(" "), CHEZMOI_GLOBAL_WITH_ARG)
    return verb in CHEZMOI_READS


def effects(rec):
    """The record with every read-only call dropped (see the module doc)."""
    out = dict(rec)
    out["git"] = [g for g in rec.get("git") or [] if not git_reads(g)]
    if rec.get("files") is not None:
        files = []
        for f in rec["files"]:
            if f[0].endswith("chezmoi_calls") and isinstance(f[2], list):
                f = [f[0], f[1], [l for l in f[2] if not chezmoi_reads(l)]]
                if not f[2]:
                    continue
            files.append(f)
        out["files"] = files
    return out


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
    bad = 0
    for fam in sorted(set(want) | set(got)):
        w = {(r["test"], r["n"]): effects(r) for r in want.get(fam, [])}
        g = {(r["test"], r["n"]): effects(r) for r in got.get(fam, [])}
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


if __name__ == "__main__":
    main()
