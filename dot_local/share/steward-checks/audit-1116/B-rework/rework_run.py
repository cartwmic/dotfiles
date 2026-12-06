#!/usr/bin/env python3
"""Rework and waste audit, Claude Code transcripts + T3 + review logs. Read-only on every source; writes only to --out.

    nice -n 10 python3 rework_run.py --start ISO_START --end ISO_END [--out DIR]

Stage 1 (rework_scan.py) reads ~/.claude/projects once into <out>/scan.sqlite (skipped if it exists for this window; --rescan forces it).
Stage 2 (rework_analysis.py) joins that with ~/.t3/userdata/statev2.sqlite and ~/.local/share/agent-traces/emitted/review and
prints one line per category, for the full window and the complete window (from AUDIT_COMPLETE_FROM; default: the whole window, so the two agree).
Cost = API-equivalent at list rates (Fable 5.2 priced as Fable 5.1).
"""
import argparse
import datetime as dt
import os
import sqlite3
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rework_scan as scan  # noqa: E402
from rework_common import iso19  # noqa: E402

# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", required=True)
    ap.add_argument("--out", default=os.path.join(os.environ.get("AUDIT_OUT") or os.path.join(os.path.expanduser("~"), ".local", "state", "steward-checks", "audit-1116"), "rework"))
    ap.add_argument("--rescan", action="store_true")
    ap.add_argument("--limit-files", type=int, default=0, help="test only: scan only the first N files")
    a = ap.parse_args()
    start_s, end_s = iso19(a.start), iso19(a.end)
    os.makedirs(a.out, exist_ok=True)
    start_ts = dt.datetime.fromisoformat(start_s).replace(tzinfo=dt.timezone.utc).timestamp()
    dbp = os.path.join(a.out, "scan.sqlite")
    need = a.rescan or not os.path.exists(dbp)
    if not need:
        try:
            c = sqlite3.connect("file:%s?mode=ro" % dbp, uri=True)
            w = c.execute("select v from meta where k='window'").fetchone()
            need = (not w) or w[0] != start_s + "/" + end_s
            c.close()
        except sqlite3.Error:
            need = True
    if need:
        print("stage 1: scanning ~/.claude/projects (slow, ~25 min)", flush=True)
        scan.scan_all(start_s, end_s, start_ts, dbp, limit=a.limit_files or None, log=lambda m: print(m, flush=True))
    import rework_analysis as analysis  # noqa: E402
    analysis.run(a, start_s, end_s, dbp)


if __name__ == "__main__":
    main()
