#!/usr/bin/env python3
"""List the ledger rows of one workstream that changed inside a time window. Read-only. No judgment.

Usage: ledger_window.py --ledger-dir DIR --workstream NAME --from ISO --to ISO --out FILE.tsv
DIR is the folder `auditing-dropped-asks/scripts/ledger_join.py dump DIR` saved (`asks.json`, `decisions.json`, `owed.json`, `READ-AT.txt`): the ledger's own
list commands print every row, so the rows are read from that saved copy. The window includes `--from` and excludes `--to`; a time with no zone is UTC.
One line per event, oldest first, in FILE.tsv: time, kind, event, id, state, summary (one line, cut at 200 characters; state is `voided` for a decision taken back, else the row's own state). Events:
  asks      opened (`at`), answered (`answered_at`), revised (`revised_at`, when it is not the opening time), closed (`closed_at`)
  decisions decided (`at`), voided (`voided_at`; the row's decided line then also reads `voided`)
  owed      opened (`at`), closed (`updated_at` of a row whose state is not `open`)
A row belongs to the workstream when its `workstream` equals NAME exactly. Owed rows with no workstream cannot be assigned: how many of them opened in the
window is printed, never listed. Prints the counts per event and the time the ledger copy was read.
Exit codes: 0 listed (an empty list is a result); 2 bad input (unreadable ledger folder, bad time).
"""
import argparse
import datetime
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
from logged import logged  # noqa: E402

TEXT = {"asks": ("summary", "question"), "decisions": ("summary",), "owed": ("what",)}


def parse(text):
    t = datetime.datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=datetime.timezone.utc)


def events(kind, row):
    at = row.get("at")
    if kind == "asks":
        out = [("opened", at), ("answered", row.get("answered_at")), ("closed", row.get("closed_at"))]
        if row.get("revised_at") != at:
            out.append(("revised", row.get("revised_at")))
        return out
    if kind == "decisions":
        return [("decided", at)] + ([("voided", row["voided_at"])] if row.get("voided_at") else [])
    return [("opened", at)] + ([("closed", row.get("updated_at"))] if row.get("state") != "open" else [])


def line(row, kind):
    text = next((row[k] for k in TEXT[kind] if isinstance(row.get(k), str) and row[k]), "")
    return " ".join(text.split())[:200]


def cli(argv, stats):
    ap = argparse.ArgumentParser(prog="ledger_window.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ledger-dir", required=True)
    ap.add_argument("--workstream", required=True)
    ap.add_argument("--from", dest="t0", required=True)
    ap.add_argument("--to", dest="t1", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    stats["folder"] = os.path.dirname(os.path.abspath(a.out))
    try:
        t0, t1 = parse(a.t0), parse(a.t1)
        ledger = {k: json.load(open(os.path.join(a.ledger_dir, f"{k}.json"), encoding="utf-8")) for k in TEXT}
        read_at = open(os.path.join(a.ledger_dir, "READ-AT.txt"), encoding="utf-8").read().strip()
    except (OSError, ValueError) as e:
        stats["reason"] = "unreadable input"
        print(f"ledger_window.py: {e}. Run ledger_join.py dump first; times are ISO 8601.", file=sys.stderr)
        return 2
    rows, counts, unassigned = [], {}, 0
    for kind, items in ledger.items():
        for row in items:
            for event, when in events(kind, row):
                if not isinstance(when, str) or not t0 <= parse(when) < t1:
                    continue
                if row.get("workstream") != a.workstream:
                    unassigned += kind == "owed" and not row.get("workstream") and event == "opened"
                    continue
                rows.append((parse(when), kind, event, row.get("id"), "voided" if row.get("voided_at") else row.get("state") or "", line(row, kind), when))
                counts[f"{kind} {event}"] = counts.get(f"{kind} {event}", 0) + 1
    rows.sort(key=lambda r: r[:4])
    with open(a.out, "w", encoding="utf-8") as f:
        f.write("time\tkind\tevent\tid\tstate\tsummary\n")
        for _, kind, event, rid, state, text, when in rows:
            f.write(f"{when}\t{kind}\t{event}\t{rid}\t{state}\t{text}\n")
    stats.update(rows=len(rows), owed_unassigned=unassigned)
    print(f"ledger read at {read_at}; {len(rows)} events: " + (", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "none") + f"; owed rows opened with no workstream: {unassigned}")
    return 0


if __name__ == "__main__":
    sys.exit(logged("ledger_window.py", "ledger-window", cli, sys.argv[1:]))
