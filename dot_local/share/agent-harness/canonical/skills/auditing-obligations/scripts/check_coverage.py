#!/usr/bin/env python3
"""Check that every obligation reached the final report with a verdict, and that every count in the report is the script's. Read-only. No judgment.

Usage: check_coverage.py OBLIGATIONS.tsv VERDICTS.tsv --report REPORT.md [--shards SHARD_DIR] [--vouch-verify FILE ...] [--helpers N] [--rounds N] [--started ISO]
  VERDICTS.tsv   one row per obligation: id, verdict (DONE PARTIAL GATED DROPPED UNVERIFIED), probe, probed_at, evidence (references/obligations.md)
  --report       the final report (Markdown). It must hold, as lines of their own, one `Counts:` line equal to the one this script prints, and `Live state read at: <ISO time>`;
                 and every obligation id on a line that also carries that id's verdict word, so no obligation can be left out of the report unseen
  --shards       also run the slice check of shard_obligations.py --verify on SHARD_DIR
  --vouch-verify run `vouch verify FILE` for each file (the report and the page to publish); one that does not pass is a problem. Without this flag the run is a check, not an audit hand-over.
Checks: every register id has exactly one verdict row and no verdict row is for an unknown id (a silent drop is an id with none); DONE, PARTIAL and DROPPED rows name the live read
(`probe`) and when it was made (`probed_at`), and the probe is not the closeout or the transcript; every row has evidence; the report agrees with VERDICTS.tsv.
Every run leaves one JSON line in ${XDG_STATE_HOME:-~/.local/state}/auditing-obligations/log.jsonl (action `check-coverage`): total, a count per verdict, silent_drops,
unverified_share, problems, and, when the run passed with --vouch-verify, `audited: true` with helpers, rounds and wall_minutes. That line is the audit's measure. Change course when
the unverified share is over 0.2 in two audits in a row (the workers are not probing) or when more than two rounds of checks are needed to pass `vouch verify`.
`vouch` is found on the search path, then at the installed agent kit's dist/vouch/cli.js; with neither, --vouch-verify exits 2.
Exit codes: 0 consistent (and verified, with --vouch-verify); 1 a problem was found (one line each); 2 bad input, an unreadable file or no `vouch`.
"""
import argparse
import datetime
import os
import re
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
from logged import logged  # noqa: E402
import obligations  # noqa: E402
import shard_obligations  # noqa: E402

KIT_VOUCH = os.path.join("~", ".local", "share", "agent-kit", "node_modules", "@cartwmic", "agent-kit", "dist", "vouch", "cli.js")


def vouch_command():
    found = shutil.which("vouch")
    if found:
        return [found]
    kit = os.path.expanduser(KIT_VOUCH)
    node = shutil.which("node")
    return [node, kit] if node and os.path.isfile(kit) else None


def has_token(line, token):
    return re.search(r"(?<![\w-])" + re.escape(token) + r"(?![\w-])", line) is not None


def check_report(text, rows, verdicts, line, problems):
    counts_lines = [l.strip() for l in text.splitlines() if l.strip().startswith("Counts:")]
    if len(counts_lines) != 1:
        problems.append(f"report: has {len(counts_lines)} lines starting 'Counts:', want exactly one: {line}")
    elif counts_lines[0] != line:
        problems.append(f"report: the Counts line is different from the script's.\n    file:   {counts_lines[0]}\n    script: {line}")
    m = re.search(r"^\s*Live state read at:\s*(\S+)", text, re.M)
    if not m:
        problems.append("report: no line `Live state read at: <ISO time>`")
    else:
        try:
            datetime.datetime.fromisoformat(m.group(1).replace("Z", "+00:00"))
        except ValueError:
            problems.append("report: the `Live state read at` time is not an ISO time")
    lines = text.splitlines()
    for r in rows:
        v = verdicts.get(r["id"])
        if v is None:
            continue
        mine = [l for l in lines if has_token(l, r["id"])]
        if not mine:
            problems.append(f"report: {r['id']} is not in the report (a silent drop)")
        elif not any(has_token(l, v["verdict"]) for l in mine):
            problems.append(f"report: {r['id']} is in the report with no line that says {v['verdict']}, its verdict in VERDICTS.tsv")


def cli(argv, stats):
    ap = argparse.ArgumentParser(prog="check_coverage.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("register")
    ap.add_argument("verdicts")
    ap.add_argument("--report", required=True)
    ap.add_argument("--shards")
    ap.add_argument("--vouch-verify", nargs="+", default=[], metavar="FILE")
    ap.add_argument("--helpers", type=int)
    ap.add_argument("--rounds", type=int)
    ap.add_argument("--started")
    a = ap.parse_args(argv)
    try:
        rows, problems = obligations.load_obligations(a.register)
        text = open(a.report, encoding="utf-8").read()
        known = {r["id"] for r in rows}
        vrows, vproblems = obligations.load_verdicts(a.verdicts, known)
        started = None
        if a.started:
            started = datetime.datetime.fromisoformat(a.started.replace("Z", "+00:00"))
            started = started if started.tzinfo else started.replace(tzinfo=datetime.timezone.utc)
    except (OSError, ValueError) as e:
        stats["reason"] = "unreadable input"
        print(f"check_coverage.py: {e}", file=sys.stderr)
        return 2
    if problems:  # a broken register cannot be counted against
        stats["reason"] = "register breaks the schema"
        print("check_coverage.py: the register breaks the schema:\n" + "\n".join(problems[:10]), file=sys.stderr)
        return 2
    problems = list(vproblems)
    verdicts = {r["id"]: r for r in vrows}
    missing = [r["id"] for r in rows if r["id"] not in verdicts]
    problems += [f"{i}: no verdict row (a silent drop): give it a verdict, UNVERIFIED if it was not checked" for i in missing]
    tally = obligations.counts(vrows)
    line = obligations.count_line(len(rows), tally)
    check_report(text, rows, verdicts, line, problems)
    if a.shards:
        problems += shard_obligations.verify(rows, a.shards)
    vouched = False
    if a.vouch_verify:
        vouch = vouch_command()
        if not vouch:
            stats["reason"] = "no vouch"
            print("check_coverage.py: `vouch` is not on the search path and the agent kit's dist/vouch/cli.js is not installed.", file=sys.stderr)
            return 2
        for path in a.vouch_verify:
            r = subprocess.run(vouch + ["verify", path], capture_output=True, text=True)
            if r.returncode != 0:
                problems.append(f"vouch verify {path}: not passed: " + (r.stderr or r.stdout).strip().replace("\n", " "))
        vouched = not any(p.startswith("vouch verify") for p in problems)
    stats.update(total=len(rows), silent_drops=len(missing), problems=len(problems), **{k.lower(): v for k, v in tally.items()},
                 unverified_share=round(tally["UNVERIFIED"] / len(rows), 3), types={t: sum(1 for r in rows if r["type"] == t) for t in obligations.TYPES if any(r["type"] == t for r in rows)})
    if problems:
        print("\n".join(problems))
        return 1
    if vouched:
        stats["audited"] = True
        for k, v in (("helpers", a.helpers), ("rounds", a.rounds)):
            if v is not None:
                stats[k] = v
        if started:
            stats["wall_minutes"] = round((datetime.datetime.now(datetime.timezone.utc) - started).total_seconds() / 60, 1)
    print(line)
    needing = sum(tally[v] for v in obligations.ATTENTION)
    print(f"{needing} of {len(rows)} obligations are PARTIAL, DROPPED or UNVERIFIED" + (": the report is not clean" if needing else ""))
    return 0


if __name__ == "__main__":
    sys.exit(logged("check_coverage.py", "check-coverage", cli, sys.argv[1:]))
