#!/usr/bin/env python3
"""The command `vouch run` runs for a check a reader (an agent) made: it turns the reader's written verdict into an exit code, tied to the exact bytes read.

Usage: check_verdict.py CHECK FILE VERDICT_FILE --writer NAME [--report REPORT.md --gate severity|all [--prior-residuals PATH]]
       check_verdict.py --items [--file FILE] REPORT.md [REPORT.md ...]
`vouch run` records a command's exit code, so a reader's judgment is recorded by running this as that command:
  vouch run recall REPORT.md --by READER -- python3 -I check_verdict.py recall {file} VERDICT-recall.md --writer WRITER
The reader writes VERDICT_FILE itself. It starts with these four lines and nothing above them:
  check: recall|precision|facts
  file-sha256: <sha-256 of FILE as the reader read it, from `sha256sum FILE`>
  reader: <the reader's seat and thread or helper name>
  verdict: PASS|FAIL
Exit codes: 0 only when the check name matches, the hash equals FILE's bytes now, the reader is named and is not --writer, and the verdict is PASS;
1 and one line saying why for anything else; 2 for bad usage or an unreadable file.
Severity gate (`--report` and `--gate severity`): the reader tags each item of its report's Repairs list [MATERIAL] or [TRIVIAL]. A check fails only on a MATERIAL or an
untagged item (untagged counts as MATERIAL). A FAIL whose items are all TRIVIAL exits 0 and prints them as `residual:` lines, so `vouch run` keeps them on the record.
A PASS that lists a MATERIAL or untagged item contradicts itself and exits 1. A FAIL with no readable report or no parseable items exits 1. `--gate all` (the default) is the old rule:
any FAIL exits 1. `--prior-residuals PATH` adds the residual lines of earlier rounds (only on exit 0).
`--items REPORT...` prints the parsed items of the reports as JSON (exit 0; exit 2 when none can be read): the vouch workflow reads its brief and its logs from this.
A phantom item is dropped before it counts. An item that quotes old text (`Change "old" to "new"`) and cites lines of FILE is dropped when the old text is on none of
those lines: its quote is not in the file. Each drop prints `dropped: <item> (<reason>)`. With `--file FILE`, `--items` gives each item's lines from FILE alone (numbers past its end are
left out), leaves phantom items out and reports `dropped`.
"""
import argparse
import hashlib
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
from logged import logged  # noqa: E402
import repair_items  # noqa: E402

CHECKS = ("recall", "precision", "facts")
OWN_LIMIT = 25  # residual lines printed, so `vouch run`'s 16 KB cap on a record's output is never reached
PRIOR_LIMIT = 40


def read_report(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return None


def phantom(item, text, file_path):
    """(True, reason) when the item quotes old text that is on none of the lines of FILE it cites; else (False, "").
    The quote is `item["change"]["old"]` only; an item with no quote, or with no cite of a line in range, is kept."""
    change = item.get("change")
    if not change:
        return False, ""
    lines = text.splitlines()
    cited = [n for n in repair_items.file_lines(item["text"], [file_path]) if 1 <= n <= len(lines)]
    if not cited:
        return False, ""
    def squash(value):
        return " ".join(value.split())
    if squash(change["old"]) in " ".join(squash(lines[n - 1]) for n in cited):
        return False, ""
    where = ", ".join(str(n) for n in cited[:5])
    return True, f"quotes \"{change['old'][:60]}\", which is not on line {where} of {os.path.basename(file_path)}"


def drop_phantoms(items, file_path):
    """(kept items, dropped as (item, reason)). Nothing is dropped when FILE cannot be read."""
    text = read_report(file_path)
    if text is None:
        return list(items), []
    kept, dropped = [], []
    for item in items:
        gone, reason = phantom(item, text, file_path)
        (dropped if gone else kept).append((item, reason))
    return [i for i, _ in kept], [(i, why) for i, why in dropped]


def items_mode(paths, file_path=None):
    by_check = {}
    sections = {}
    readable = 0
    dropped_total = 0
    if file_path is not None and read_report(file_path) is None:
        print("check_verdict.py: cannot read the checked file", file=sys.stderr)
        return 2
    for p in paths:
        m = re.match(r"^(recall|precision|facts)-r\d+\.md$", os.path.basename(p))
        text = read_report(p)
        if not m or text is None:
            continue
        readable += 1
        parsed = repair_items.parse_report(text)
        items = parsed["items"]
        if file_path is not None:
            limit = len(read_report(file_path).splitlines())
            for item in items:
                item["lines"] = [n for n in repair_items.file_lines(item["text"], [file_path]) if n <= limit]
            items, dropped = drop_phantoms(items, file_path)
            dropped_total += len(dropped)
        by_check[m.group(1)] = items
        sections[m.group(1)] = {"section": parsed["section"], "empty": parsed["empty"]}
    if not readable:
        print("check_verdict.py: no readable report", file=sys.stderr)
        return 2
    summary = repair_items.summarize(by_check)
    out = {"checks": {c: {**sections[c], "items": by_check[c]} for c in by_check}, **summary}
    if file_path is not None:
        out["dropped"] = dropped_total
    print(json.dumps(out))
    return 0


def residual_lines(items, prior_path):
    own = [f"residual: {repair_items.lines_label(i)} {repair_items.one_line(i['text'])}" for i in items]
    out = [f"residuals: {len(own)}"] + own[:OWN_LIMIT]
    if len(own) > OWN_LIMIT:
        out.append(f"\u2026and {len(own) - OWN_LIMIT} more")
    if prior_path:
        prior = []
        try:
            with open(prior_path, encoding="utf-8", errors="replace") as fh:
                prior = [ln.rstrip("\n") for ln in fh if ln.strip()]
        except OSError:
            pass
        out += [f"prior {repair_items.one_line(ln)}" for ln in prior[:PRIOR_LIMIT]]
        if len(prior) > PRIOR_LIMIT:
            out.append(f"\u2026and {len(prior) - PRIOR_LIMIT} more")
    return out


def severity_decision(a, head, now, stats):
    """The table for `--report` with `--gate severity`, once the head checks passed. Returns (exit code, printed lines)."""
    verdict = head.get("verdict")
    text = read_report(a.report)
    first = f"{a.check}: PASS by {head['reader']} on {now[:12]} ({a.verdict_file})"
    if text is None:
        if verdict == "PASS":
            return 0, [first] + residual_lines([], a.prior_residuals)[1:]
        stats["why"] = "no report to read tags from"
        return 1, [f"{a.check}: not passed: the reader's verdict is 'FAIL' and there is no report to read tags from ({a.report})"]
    parsed = repair_items.parse_report(text)
    items = parsed["items"]
    kept, dropped = drop_phantoms(items, a.file)
    stats["dropped"] = len(dropped)
    notes = [f"dropped: {repair_items.one_line(i['text'])} ({why})" for i, why in dropped]
    hard = [i for i in kept if i["severity"] != "trivial"]
    soft = [i for i in kept if i["severity"] == "trivial"]
    untagged = sum(1 for i in hard if i["severity"] == "untagged")
    stats.update(material=len(hard), trivial=len(soft), untagged=untagged)
    if verdict == "PASS":
        if hard:
            stats["why"] = "PASS lists material items"
            return 1, notes + [f"{a.check}: not passed: PASS with {len(hard)} material ({untagged} untagged) items: the reader contradicts itself ({a.report})"]
        return 0, notes + [first] + residual_lines(soft, a.prior_residuals)
    if not parsed["section"] or not items:
        stats["why"] = "FAIL with no Repairs items"
        return 1, notes + [f"{a.check}: not passed: the reader's verdict is 'FAIL' and its report has no Repairs items to tag ({a.report})"]
    if hard:
        stats["why"] = "material items"
        return 1, notes + [f"{a.check}: not passed: {len(hard)} material ({untagged} untagged), {len(soft)} trivial ({a.report})"]
    return 0, notes + [f"{a.check}: PASS (severity gate: only {len(soft)} trivial finding(s), left unfixed) by {head['reader']} on {now[:12]} ({a.verdict_file})"] + residual_lines(soft, a.prior_residuals)


def cli(argv, stats):
    if argv and argv[0] == "--items":
        stats["check"] = "items"
        rest = list(argv[1:])
        file_path = None
        if "--file" in rest:
            at = rest.index("--file")
            if at + 1 >= len(rest):
                print("check_verdict.py: --file needs the checked file", file=sys.stderr)
                return 2
            file_path = rest[at + 1]
            del rest[at:at + 2]
        return items_mode(rest, file_path)
    ap = argparse.ArgumentParser(prog="check_verdict.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("check", choices=CHECKS)
    ap.add_argument("file")
    ap.add_argument("verdict_file")
    ap.add_argument("--writer", required=True, help="who wrote FILE: the reader may not be this name")
    ap.add_argument("--report", help="the reader's report (its Repairs list is read for [MATERIAL]/[TRIVIAL] tags)")
    ap.add_argument("--gate", choices=("severity", "all"), default="all", help="severity: a check fails only on a MATERIAL or untagged item; all (default): any FAIL fails")
    ap.add_argument("--prior-residuals", help="a file of residual lines from earlier rounds, printed after this report's own")
    a = ap.parse_args(argv)
    try:
        lines = open(a.verdict_file, encoding="utf-8").read().splitlines()
        now = hashlib.sha256(open(a.file, "rb").read()).hexdigest()
    except OSError as e:
        stats["reason"] = "unreadable file"
        print(f"check_verdict.py: {e}", file=sys.stderr)
        return 2
    head = {}
    for line in lines[:12]:
        m = re.match(r"^(check|file-sha256|reader|verdict):\s*(\S.*?)\s*$", line)
        if m:
            head.setdefault(m.group(1), m.group(2))
    why = None
    if head.get("check") != a.check:
        why = f"the verdict is for check {head.get('check')!r}, not {a.check!r}"
    elif head.get("file-sha256") != now:
        why = f"the reader read other bytes (verdict {str(head.get('file-sha256'))[:12]}, file now {now[:12]})"
    elif not head.get("reader"):
        why = "the verdict names no reader"
    elif head["reader"].strip().lower() == a.writer.strip().lower():
        why = f"the reader {head['reader']!r} is the file's writer"
    elif head.get("verdict") != "PASS" and not (a.report and a.gate == "severity" and head.get("verdict") == "FAIL"):
        why = f"the reader's verdict is {head.get('verdict')!r}"
    stats["check"] = a.check
    if why:
        stats["why"] = why
        print(f"{a.check}: not passed: {why} ({a.verdict_file})")
        return 1
    if a.report and a.gate == "severity":
        code, printed = severity_decision(a, head, now, stats)
        for row in printed:
            print(row)
        return code
    print(f"{a.check}: PASS by {head['reader']} on {now[:12]} ({a.verdict_file})")
    return 0


if __name__ == "__main__":
    sys.exit(logged("check_verdict.py", "check-verdict", cli, sys.argv[1:]))
