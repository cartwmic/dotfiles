#!/usr/bin/env python3
"""Append the audit's own line to the skill's log, once every report file has passed `vouch verify`. Writes nothing otherwise.

Usage: log_audit.py --register REGISTER.tsv --join JOIN.tsv --window WINDOW.json --helpers N --rounds N --started ISO --report FILE [FILE ...]
The numbers come from the files, not from the caller: parts on each side from the register, statements and statements with no ledger row from the
join file, the window from WINDOW.json. The caller gives what no file holds: helpers used, rounds of checks until `vouch verify` passed, and the
time the audit started (the wall time is now minus that). The line goes to `${XDG_STATE_HOME:-~/.local/state}/auditing-dropped-asks/log.jsonl`
(action `log-audit`, outcome ok). The change-course number: more than two rounds of checks on a report means the writer's checklist
(references/repair.md) is missing something.
`vouch` is found on the search path, then at the installed agent kit's `dist/vouch/cli.js`. With neither, exit 2.
Exit codes: 0 logged; 1 a report file did not pass `vouch verify` (nothing logged as an audit); 2 bad input or no `vouch`.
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
import register  # noqa: E402

KIT_VOUCH = os.path.join("~", ".local", "share", "agent-kit", "node_modules", "@cartwmic", "agent-kit", "dist", "vouch", "cli.js")


def vouch_command():
    found = shutil.which("vouch")
    if found:
        return [found]
    kit = os.path.expanduser(KIT_VOUCH)
    node = shutil.which("node")
    return [node, kit] if node and os.path.isfile(kit) else None


def cli(argv, stats):
    ap = argparse.ArgumentParser(prog="log_audit.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--register", required=True)
    ap.add_argument("--join", required=True)
    ap.add_argument("--window", required=True)
    ap.add_argument("--helpers", type=int, required=True)
    ap.add_argument("--rounds", type=int, required=True)
    ap.add_argument("--started", required=True)
    ap.add_argument("--report", nargs="+", required=True)
    a = ap.parse_args(argv)
    vouch = vouch_command()
    if not vouch:
        stats["reason"] = "no vouch"
        print("log_audit.py: `vouch` is not on the search path and the agent kit's dist/vouch/cli.js is not installed.", file=sys.stderr)
        return 2
    try:
        rows, problems = register.load(a.register)
        window = json.load(open(a.window, encoding="utf-8"))
        join = [l.rstrip("\n").split("\t") for l in open(a.join, encoding="utf-8")][1:]
        started = datetime.datetime.fromisoformat(a.started.replace("Z", "+00:00"))
        if started.tzinfo is None:
            started = started.replace(tzinfo=datetime.timezone.utc)
    except (OSError, ValueError) as e:
        stats["reason"] = "unreadable input"
        print(f"log_audit.py: {e}", file=sys.stderr)
        return 2
    if problems:
        stats["reason"] = "register breaks the schema"
        print("log_audit.py: the register breaks the schema; run count_register.py:\n" + "\n".join(problems[:5]), file=sys.stderr)
        return 2
    failed = []
    for path in a.report:
        r = subprocess.run(vouch + ["verify", path], capture_output=True, text=True)
        if r.returncode != 0:
            failed.append(path)
            print((r.stderr or r.stdout).strip())
    if failed:
        stats["reason"] = "vouch verify did not pass"
        stats["failed_files"] = len(failed)
        return 1
    classes = [r[3] for r in join if len(r) > 3 and (r[7] if len(r) > 7 else "owner") == "owner"]
    apart = [r[7] for r in join if len(r) > 7 and r[7] != "owner"]
    by_side, _ = register.counts(rows)
    stats.update(
        window_from=window.get("from"), window_to=window.get("to"),
        owner_parts=sum(by_side["owner"].values()), agent_parts=sum(by_side["agent"].values()),
        statements=len(classes), joinable=classes.count("linked") + classes.count("unlinked"), unlinked=classes.count("unlinked"),
        agent_statements=apart.count("agent"), cannot_tell_statements=apart.count("cannot_tell"),
        helpers=a.helpers, rounds=a.rounds,
        wall_minutes=round((datetime.datetime.now(datetime.timezone.utc) - started).total_seconds() / 60, 1),
        reports=len(a.report),
    )
    print("audit logged: " + ", ".join(f"{k}={stats[k]}" for k in ("window_from", "window_to", "owner_parts", "agent_parts", "unlinked", "joinable", "helpers", "rounds", "wall_minutes")))
    return 0


if __name__ == "__main__":
    sys.exit(logged("log_audit.py", "log-audit", cli, sys.argv[1:]))
