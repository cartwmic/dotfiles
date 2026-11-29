#!/usr/bin/env python3
"""Join the owner's statements to the coordinator's ledger, and say how many have no ledger row at all. Read-only. No judgment.

Usage:
  ledger_join.py dump LEDGER_DIR [--ledger COMMAND]
      Read the ledger (`COMMAND list asks|decisions|owed|grants --json`, default COMMAND `ledger`) and save it in LEDGER_DIR, with the time it was read.
  ledger_join.py join --statements FILE [FILE ...] --ledger-dir LEDGER_DIR --out OUT_DIR [--min-words 6]
      FILE is JSON lines with `id`, `time`, `text` (and optionally `line` and `author`): STATEMENTS.jsonl from cut_window.py, plus any file of the
      same shape for statements made elsewhere (answers on pages; no `author` means the owner). `author` is owner, agent or cannot_tell: only the
      owner's statements are counted as the owner's. The others are joined and classed in JOIN.tsv too, and counted apart on the Join line. A statement is linked to a ledger row when the row's text holds MIN_WORDS or more
      words of it in a row, ignoring case and punctuation. A statement of fewer words cannot be told from a common phrase: it is counted as
      short, not as unlinked. Every text field of a row counts (summary, question, answer, why, evidence, options and the rest).
      Writes JOIN.tsv (one line per statement: id, line, time, class, rows, covered, first words, author) and JOIN-META.json; prints the Join line.
      `covered` is the percent of the statement's words inside a shared run of MIN_WORDS: a statement that quotes the agent's own earlier
      words can link to rows that quote the same words, so a low `covered` on a link is a weak link for a reader to confirm.
Exit codes: 0 done (unlinked statements are the result, not an error); 2 bad or unreadable input, or no ledger command to read.
A ledger row that cites a statement by its time or its number and quotes none of its words is not found: the readers settle those.
"""
import argparse
import collections
import datetime
import json
import os
import re
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
from logged import logged  # noqa: E402

KINDS = ("asks", "decisions", "owed", "grants")
SINGULAR = {"asks": "ask", "decisions": "decision", "owed": "owed", "grants": "grant"}


def words(text):
    return re.sub(r"[\W_]+", " ", text.lower()).split()


def strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from strings(v)


def grams(ws, k):
    return {" ".join(ws[i:i + k]) for i in range(len(ws) - k + 1)}


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def dump(a, stats):
    command = shutil.which(a.ledger) if os.sep not in a.ledger else (a.ledger if os.access(a.ledger, os.X_OK) else None)
    if not command:
        stats["reason"] = "no ledger command"
        print(f"ledger_join.py: no ledger command here ({a.ledger!r} is not on the search path). The join needs the coordinator's ledger; without it, say in the report that no statement could be tied to a row.", file=sys.stderr)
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
            print(f"ledger_join.py: `{command} list {kind} --json` exited {r.returncode} and printed no JSON list: {(r.stderr or r.stdout)[:300]}", file=sys.stderr)
            return 2
        with open(os.path.join(a.ledger_dir, f"{kind}.json"), "w", encoding="utf-8") as f:
            json.dump(rows, f)
        counts[kind] = len(rows)
    with open(os.path.join(a.ledger_dir, "READ-AT.txt"), "w", encoding="utf-8") as f:
        f.write(stamp + "\n")
    stats.update(counts)
    print(f"ledger read at {stamp}: " + ", ".join(f"{k} {v}" for k, v in counts.items()))
    return 0


def load_statements(paths):
    out = []
    for p in paths:
        for n, line in enumerate(open(p, encoding="utf-8"), 1):
            if not line.strip():
                continue
            d = json.loads(line)
            if not all(isinstance(d.get(k), str) for k in ("id", "time", "text")):
                raise ValueError(f"{p}:{n}: a statement needs string id, time and text")
            if d.get("author", "owner") not in ("owner", "agent", "cannot_tell"):
                raise ValueError(f"{p}:{n}: author must be owner, agent or cannot_tell")
            out.append(d)
    return out


def join_line(tally, apart):
    return (f"Join: statements={sum(tally.values())} joinable={tally['linked'] + tally['unlinked']} linked={tally['linked']} unlinked={tally['unlinked']} short={tally['short']}"
            f" agent={sum(apart['agent'].values())} cannot_tell={sum(apart['cannot_tell'].values())} cannot_tell_unlinked={apart['cannot_tell']['unlinked']}")


def join(a, stats):
    try:
        statements = load_statements(a.statements)
        ledger = {k: json.load(open(os.path.join(a.ledger_dir, f"{k}.json"), encoding="utf-8")) for k in KINDS}
        read_at = open(os.path.join(a.ledger_dir, "READ-AT.txt"), encoding="utf-8").read().strip()
    except (OSError, ValueError) as e:
        stats["reason"] = "unreadable input"
        print(f"ledger_join.py: {e}. Run `ledger_join.py dump` first, and give statements as JSON lines.", file=sys.stderr)
        return 2
    if a.min_words < 2:
        stats["reason"] = "min-words below 2"
        print("ledger_join.py: --min-words must be at least 2", file=sys.stderr)
        return 2
    index = {}
    for kind, rows in ledger.items():
        for row in rows:
            ref = f"{SINGULAR[kind]}#{row.get('id')}"
            for g in grams(words(" ".join(strings(row))), a.min_words):
                index.setdefault(g, set()).add(ref)
    os.makedirs(a.out, exist_ok=True)
    tally = {"linked": 0, "unlinked": 0, "short": 0}
    apart = {"agent": collections.Counter(), "cannot_tell": collections.Counter()}
    with open(os.path.join(a.out, "JOIN.tsv"), "w", encoding="utf-8") as f:
        f.write("id\tline\ttime\tclass\trows\tcovered\twords\tauthor\n")
        for s in statements:
            ws = words(s["text"])
            refs, hit = set(), set()
            for i in range(len(ws) - a.min_words + 1):
                found = index.get(" ".join(ws[i:i + a.min_words]))
                if found:
                    refs |= found
                    hit.update(range(i, i + a.min_words))
            refs = sorted(refs)
            covered = round(100 * len(hit) / len(ws)) if ws else 0
            cls = "short" if len(ws) < a.min_words else "linked" if refs else "unlinked"
            author = s.get("author", "owner")
            (apart[author] if author in apart else tally)[cls] += 1
            f.write("\t".join([s["id"], str(s.get("line", "")), s["time"], cls, ";".join(refs), str(covered), " ".join(ws[:12]), author]) + "\n")
    owner = sum(tally.values())
    meta = {"ledger_read_at": read_at, "min_words": a.min_words, "ledger_rows": {k: len(v) for k, v in ledger.items()}, "statements": owner, **tally,
            "agent": dict(apart["agent"]), "cannot_tell": dict(apart["cannot_tell"])}
    with open(os.path.join(a.out, "JOIN-META.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2)
        f.write("\n")
    joinable = tally["linked"] + tally["unlinked"]
    stats.update(statements=owner, joinable=joinable, **tally, agent=sum(apart["agent"].values()), cannot_tell=sum(apart["cannot_tell"].values()))
    print(join_line(tally, apart))
    return 0


def cli(argv, stats):
    ap = argparse.ArgumentParser(prog="ledger_join.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("dump", help="save the ledger's rows and the time they were read")
    d.add_argument("ledger_dir")
    d.add_argument("--ledger", default="ledger", help="the ledger command (default: ledger on the search path)")
    j = sub.add_parser("join", help="link statements to ledger rows by quoted words")
    j.add_argument("--statements", nargs="+", required=True)
    j.add_argument("--ledger-dir", required=True)
    j.add_argument("--out", required=True)
    j.add_argument("--min-words", type=int, default=6)
    a = ap.parse_args(argv)
    return dump(a, stats) if a.cmd == "dump" else join(a, stats)


if __name__ == "__main__":
    sys.exit(logged("ledger_join.py", "ledger-join", cli, sys.argv[1:]))
