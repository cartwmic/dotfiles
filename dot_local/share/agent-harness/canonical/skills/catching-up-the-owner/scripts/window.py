#!/usr/bin/env python3
"""Find where a catch-up window starts: the owner's last own message before a given time, in one session record. No judgment.

Usage: window.py RECORD.jsonl --before ISO --out OUT_DIR [--agent-prefix REGEX ...]
`--before` is the time of the owner's request for a catch-up (his message is not inside the window). A time with no zone is UTC.
The record is cut by the auditing-dropped-asks skill's `cut_window.py`, run as a command over the 6 hours before `--before`, then the 48 hours, then the
whole record before it, stopping at the first cut that holds a message of the owner's. The cutter's STATEMENTS.jsonl lists them; a line that begins
`Builder (`, `Builder finished`, `Builder report(s)`, `Builder status`, or `From` and a seat name (builder, lead, planner, reviewer, coordinator; `the` may come between) is added to the cutter's own markers (`Delegated task`, `Coordinator`, `mcp:`, task notices) as an agent's report; so is a line that
begins like any `--agent-prefix REGEX` (repeatable), for a start that turns out to be an agent's unmarked report.
Writes into OUT_DIR:
  WINDOW-START.json     start (ISO), basis (`owner-message`, or `session-start` when he has no earlier message), request (ISO), line of the start
  OWNER-MESSAGES.jsonl  his messages from the start (inclusive) to `--before` (exclusive): id, line, time, text. Read by page_check.py.
Prints one line: start, basis, request, number of messages. It prints no message text. The cutter's scratch files are removed.
Exit codes: 0 start found; 1 the record holds nothing before `--before`; 2 bad input (no such record, bad time, the cutter refused it).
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

CUTTER = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))), "auditing-dropped-asks", "scripts", "cut_window.py")
AGENT_PREFIXES = (r"Builder(?: \(|\s+(?:finished|reports?|status)\b)", r"From (?:the )?(?:builder|lead|planner|reviewer|coordinator)\b")
WIDTHS = ("6", "48")


def parse(text):
    t = datetime.datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=datetime.timezone.utc)


def stamp(t):
    return t.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def cut(record, scratch, before, width, extra):
    when = ["--hours", width, "--end", stamp(before)] if width else ["--from", "1970-01-01T00:00:00Z", "--to", stamp(before)]
    prefixes = [x for p in (*AGENT_PREFIXES, *extra) for x in ("--agent-prefix", p)]
    return subprocess.run([sys.executable, "-I", CUTTER, record, scratch, *when, *prefixes], capture_output=True, text=True)


def read_statements(scratch):
    with open(os.path.join(scratch, "STATEMENTS.jsonl"), encoding="utf-8") as f:
        return sorted((json.loads(l) for l in f if l.strip()), key=lambda s: (s["time"], s["line"]))


def first_time(scratch):
    with open(os.path.join(scratch, "INDEX.tsv"), encoding="utf-8") as f:
        return min(row.split("\t")[1] for row in f.read().splitlines()[1:])


def cli(argv, stats):
    ap = argparse.ArgumentParser(prog="window.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("record")
    ap.add_argument("--before", required=True, help="the time of the owner's request, ISO 8601")
    ap.add_argument("--out", required=True, help="output folder (the only place written)")
    ap.add_argument("--agent-prefix", action="append", default=[], metavar="REGEX", help="extra start-of-line pattern that marks an agent's report (repeatable)")
    a = ap.parse_args(argv)
    stats["folder"] = os.path.abspath(a.out)
    try:
        before = parse(a.before)
    except ValueError as e:
        stats["reason"] = "bad time"
        print(f"window.py: --before is not an ISO 8601 time: {e}", file=sys.stderr)
        return 2
    if not os.path.isfile(a.record):
        stats["reason"] = "no record"
        print(f"window.py: no such record: {a.record}", file=sys.stderr)
        return 2
    if not os.path.isfile(CUTTER):
        stats["reason"] = "no cutter"
        print(f"window.py: the auditing-dropped-asks skill's cutter is not at {CUTTER}", file=sys.stderr)
        return 2
    os.makedirs(a.out, exist_ok=True)
    scratch = os.path.join(a.out, "cut-scratch")
    try:
        statements, basis, start, line = [], "owner-message", None, None
        for width in (*WIDTHS, None):
            r = cut(a.record, scratch, before, width, a.agent_prefix)
            if r.returncode == 2:
                stats["reason"] = "cutter refused"
                print(f"window.py: the cutter refused the record: {r.stderr.strip()[:300]}", file=sys.stderr)
                return 2
            if r.returncode == 0:
                statements = read_statements(scratch)
                if statements:
                    break
        if statements:
            last = statements[-1]
            start, line = last["time"], last["line"]
        elif r.returncode == 0:
            basis, start, line = "session-start", first_time(scratch), None
        else:
            stats["reason"] = "nothing before"
            print(f"window.py: the record holds nothing before {stamp(before)}", file=sys.stderr)
            return 1
        messages = [s for s in statements if s["time"] >= start]
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    with open(os.path.join(a.out, "OWNER-MESSAGES.jsonl"), "w", encoding="utf-8") as f:
        for s in messages:
            f.write(json.dumps({k: s[k] for k in ("id", "line", "time", "text")}) + "\n")
    with open(os.path.join(a.out, "WINDOW-START.json"), "w", encoding="utf-8") as f:
        json.dump({"start": start, "basis": basis, "request": stamp(before), "line": line}, f, indent=2)
        f.write("\n")
    stats.update(basis=basis, owner_messages=len(messages))
    print(f"window: start={start} basis={basis} request={stamp(before)} owner_messages={len(messages)}")
    return 0


if __name__ == "__main__":
    sys.exit(logged("window.py", "window", cli, sys.argv[1:]))
