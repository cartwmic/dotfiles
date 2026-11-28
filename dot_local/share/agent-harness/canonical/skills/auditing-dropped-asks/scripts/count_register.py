#!/usr/bin/env python3
"""Count a register of audit findings, and check that every report file agrees with it. Read-only. No judgment.

Usage: count_register.py REGISTER.tsv [--table DROPPED.tsv] [--report DROPPED.md] [--one-page ONE-PAGE.md] [--join JOIN.tsv] [--max-words 450]
With only REGISTER.tsv: checks the register against the schema (references/register.md) and prints the one `Counts:` line every report file must carry.
Each file named after it is checked against the register:
  --table     the items-not-done table (TSV with `id` and `verdict` columns): it holds exactly the register rows whose verdict needs attention, each with its verdict
  --report    the full findings (Markdown): one `Counts:` line equal to the register's, and a `Live state read at: <ISO time>` line
  --one-page  the page for the owner: the same `Counts:` line, and no more than --max-words words (the machine lines are not counted)
  --join      JOIN.tsv from ledger_join.py: the report and the one-page must also carry its `Join:` line, recounted from the file (only the owner's statements are `statements`; `agent` and `cannot_tell` are counted apart)
Every count in a report is therefore made by this script, not typed. Run it before handing a report over and in every check.
Exit codes: 0 consistent; 1 a problem was found (one line each); 2 bad input or an unreadable file.
"""
import argparse
import collections
import datetime
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
from logged import logged  # noqa: E402
import ledger_join  # noqa: E402
import register  # noqa: E402

MACHINE = re.compile(r"^\s*(Counts|Join):.*$", re.M)


def join_line(path):
    tally = {"linked": 0, "unlinked": 0, "short": 0}
    apart = {"agent": collections.Counter(), "cannot_tell": collections.Counter()}
    with open(path, encoding="utf-8") as f:
        next(f, None)
        for line in f:
            cells = line.rstrip("\n").split("\t")
            if len(cells) > 3 and cells[3] in tally:
                author = cells[7] if len(cells) > 7 else "owner"
                (apart[author] if author in apart else tally)[cells[3]] += 1
    return ledger_join.join_line(tally, apart), tally


def lines_with(text, prefix):
    return [l.strip() for l in text.splitlines() if l.strip().startswith(prefix)]


def check_machine_lines(name, text, want, problems):
    for prefix, line in want.items():
        found = lines_with(text, prefix)
        if len(found) != 1:
            problems.append(f"{name}: has {len(found)} lines starting {prefix!r}, want exactly one: {line}")
        elif found[0] != line:
            problems.append(f"{name}: the {prefix} line is different from the script's.\n    file:   {found[0]}\n    script: {line}")


def cli(argv, stats):
    ap = argparse.ArgumentParser(prog="count_register.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("register")
    ap.add_argument("--table")
    ap.add_argument("--report")
    ap.add_argument("--one-page", dest="one_page")
    ap.add_argument("--join")
    ap.add_argument("--max-words", type=int, default=450)
    a = ap.parse_args(argv)
    try:
        rows, problems = register.load(a.register)
        texts = {k: open(v, encoding="utf-8").read() for k, v in (("report", a.report), ("one-page", a.one_page), ("table", a.table)) if v}
        joined = join_line(a.join) if a.join else None
    except OSError as e:
        stats["reason"] = "unreadable file"
        print(f"count_register.py: {e}", file=sys.stderr)
        return 2
    line = register.count_line(rows)
    stats["rows"] = len(rows)
    want = {"Counts:": line}
    if joined:
        want["Join:"] = joined[0]
        stats.update(unlinked=joined[1]["unlinked"])
    for name in ("report", "one-page"):
        if name in texts:
            check_machine_lines(name, texts[name], want, problems)
    if "report" in texts and not re.search(r"^\s*Live state read at:\s*\d{4}-\d\d-\d\dT\d\d:\d\d", texts["report"], re.M):
        problems.append("report: no line `Live state read at: <ISO time>`")
    if "report" in texts:
        try:
            m = re.search(r"^\s*Live state read at:\s*(\S+)", texts["report"], re.M)
            if m:
                datetime.datetime.fromisoformat(m.group(1).replace("Z", "+00:00"))
        except ValueError:
            problems.append("report: the Live state read at time is not an ISO time")
    if "one-page" in texts:
        n = len(MACHINE.sub("", texts["one-page"]).split())
        stats["one_page_words"] = n
        if n > a.max_words:
            problems.append(f"one-page: {n} words, limit {a.max_words}")
    if "table" in texts:
        table = [l.split("\t") for l in texts["table"].splitlines() if l.strip()]
        head = table[0] if table else []
        if "id" not in head or "verdict" not in head:
            problems.append("table: needs the columns id and verdict")
        else:
            got = {}
            for r in table[1:]:
                got[r[head.index("id")]] = r[head.index("verdict")] if len(r) > head.index("verdict") else ""
            need = {r["id"]: r["verdict"] for r in rows if r["verdict"] in register.ATTENTION.get(r["side"], ())}
            for i in sorted(set(need) - set(got)):
                problems.append(f"table: {i} ({need[i]}) is in the register and not in the table")
            for i in sorted(set(got) - set(need)):
                problems.append(f"table: {i} is in the table and is not a row needing attention in the register")
            for i in sorted(set(got) & set(need)):
                if got[i] != need[i]:
                    problems.append(f"table: {i} has verdict {got[i]!r}, the register says {need[i]!r}")
    stats["problems"] = len(problems)
    if problems:
        print("\n".join(problems))
        return 1
    print(line)
    if joined:
        print(joined[0])
    return 0


if __name__ == "__main__":
    sys.exit(logged("count_register.py", "count-register", cli, sys.argv[1:]))
