#!/usr/bin/env python3
"""The command `vouch run` runs for a check a reader (an agent) made: it turns the reader's written verdict into an exit code, tied to the exact bytes read.

Usage: check_verdict.py CHECK FILE VERDICT_FILE --writer NAME
`vouch run` records a command's exit code, so a reader's judgment is recorded by running this as that command:
  vouch run recall REPORT.md --by READER -- python3 -I check_verdict.py recall {file} VERDICT-recall.md --writer WRITER
The reader writes VERDICT_FILE itself. It starts with these four lines and nothing above them:
  check: recall|precision|facts
  file-sha256: <sha-256 of FILE as the reader read it, from `sha256sum FILE`>
  reader: <the reader's seat and thread or helper name>
  verdict: PASS|FAIL
Exit 0 only when the check name matches, the hash equals FILE's bytes now, the reader is named and is not --writer, and the verdict is PASS.
Exit 1 and one line saying why for anything else. Exit 2 for bad usage or an unreadable file.
"""
import argparse
import hashlib
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
from logged import logged  # noqa: E402

CHECKS = ("recall", "precision", "facts")


def cli(argv, stats):
    ap = argparse.ArgumentParser(prog="check_verdict.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter, epilog="Exit codes: 0 PASS recorded for these bytes; 1 not passed; 2 bad input.")
    ap.add_argument("check", choices=CHECKS)
    ap.add_argument("file")
    ap.add_argument("verdict_file")
    ap.add_argument("--writer", required=True, help="who wrote FILE: the reader may not be this name")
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
        m = re.match(r"^(check|file-sha256|reader|verdict):\s*(.+?)\s*$", line)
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
    elif head.get("verdict") != "PASS":
        why = f"the reader's verdict is {head.get('verdict')!r}"
    stats["check"] = a.check
    if why:
        stats["why"] = why
        print(f"{a.check}: not passed: {why} ({a.verdict_file})")
        return 1
    print(f"{a.check}: PASS by {head['reader']} on {now[:12]} ({a.verdict_file})")
    return 0


if __name__ == "__main__":
    sys.exit(logged("check_verdict.py", "check-verdict", cli, sys.argv[1:]))
