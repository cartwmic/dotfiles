#!/usr/bin/env python3
"""Checks for the Linux qmd-refresh timer (docs/qmd.md "Linux timer"). Python standard library only.

    qmd_refresh_check.py enabled        exit 0 only when the approval row allows this host to run the timer
    qmd_refresh_check.py collections    exit 0 only when every qmd collection has at least one file

`enabled` is the unit's ExecCondition. It reads the `qmd-refresh` block of the approvals file
($SCHEDULE_APPROVALS_FILE, default ~/.config/agent-harness/schedule-approvals.yaml) and exits 0 only when that block has
`enabled: true`, this host is in its `hosts:` list (the hostname, or STEWARD_HOSTNAME) and it names who approved it and when (`approved_by` not empty,
`approved_at` a YYYY-MM-DD date; the same rule as scheduleApproval in dot_t3/workflows/stewards.ts). Anything else exits 1, which systemd reads as
"skip this run quietly" (not a failure). The outcome is one JSON line in $QMD_REFRESH_LOG_DIR/qmd-refresh-check.jsonl:
  enabled | row-missing | unreadable | host-not-listed | disabled | approval-incomplete
(checked in that order after the file is read; this reader keeps its own contract that `hosts:` must be present, as an inline `[a, b]` list, compared case-sensitively.)

`collections` runs `qmd collection list` ($QMD_BIN, default qmd), prints `collection=<name> files=<N>` for each, and appends one JSON line
to $QMD_REFRESH_LOG_DIR/collection-counts.jsonl: {ts, action, outcome, total, empty (the names), counts, duration_ms}. outcome is pass | empty |
unparseable | error. It exits 1 on any collection with 0 files, on output it cannot read, or when qmd fails. QMD_COLLECTIONS_ALLOW_EMPTY
(comma-separated names) lists collections that may be empty; `cursor-sessions` and `antigravity-sessions` are also allowed to be empty while
none of their local source directories exist on this host.

QMD_REFRESH_LOG_DIR defaults to ~/.local/state/qmd-refresh.
"""
import json
import os
import re
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROW = "qmd-refresh"


def log_dir():
    return Path(os.environ.get("QMD_REFRESH_LOG_DIR") or Path.home() / ".local/state/qmd-refresh")


def record(name, row):
    row = dict(ts=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), **row)
    try:
        d = log_dir()
        d.mkdir(parents=True, exist_ok=True)
        with open(d / name, "a") as f:
            f.write(json.dumps(row, sort_keys=True) + "\n")
    except OSError as e:
        print("qmd_refresh_check: could not write the log: %s" % e, file=sys.stderr)


def hostname():
    return os.environ.get("STEWARD_HOSTNAME") or socket.gethostname().split(".")[0]


def scalar(rest):
    """One YAML scalar: a quoted value is its inside; an unquoted one stops at a ` #` comment; `null` and `~` are empty."""
    rest = rest.strip()
    quoted = re.match(r"^([\"'])(.*?)\1\s*(?:#.*)?$", rest)
    if quoted:
        return quoted.group(2).strip()
    bare = re.sub(r"(^|\s)#.*$", "", rest).strip()
    return "" if bare in ("null", "~") else bare


APPROVED_AT = re.compile(r"^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$")


def read_block(text, name):
    """The (enabled, hosts, approved_by, approved_at) of the `schedules:` entry called `name`, or None when it has no block. A line parser, not YAML."""
    inside, found, enabled, hosts, by, at = False, False, None, None, None, None
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        body = line.strip()
        if indent == 2 and body.endswith(":"):
            inside = body[:-1].strip("\"'") == name
            found = found or inside
            continue
        if indent <= 2:
            inside = False
            continue
        if not inside:
            continue
        key, _, value = body.partition(":")
        if key in ("approved_by", "approved_at"):
            if key == "approved_by" and by is None:
                by = scalar(value)
            elif key == "approved_at" and at is None:
                at = scalar(value)
            continue
        value = value.split(" #")[0].strip()
        if key == "enabled":
            enabled = value.lower()
        elif key == "hosts":
            hosts = [h.strip().strip("\"'") for h in value.strip("[]").split(",") if h.strip()]
    return (enabled, hosts, by or "", at or "") if found else None


def approval_outcome(text, name, host):
    """enabled | row-missing | host-not-listed | disabled | approval-incomplete, in that order of checking."""
    block = read_block(text, name)
    if block is None:
        return "row-missing"
    if host not in (block[1] or []):
        return "host-not-listed"
    if block[0] != "true":
        return "disabled"
    if block[2] == "" or not APPROVED_AT.match(block[3]):
        return "approval-incomplete"
    return "enabled"


def cmd_enabled():
    path = Path(os.environ.get("SCHEDULE_APPROVALS_FILE") or Path.home() / ".config/agent-harness/schedule-approvals.yaml")
    host = hostname()
    try:
        text = path.read_text()
    except OSError:
        outcome = "unreadable"
    else:
        outcome = approval_outcome(text, ROW, host)
    record("qmd-refresh-check.jsonl", {"action": "approval-gate", "outcome": outcome, "host": host})
    if outcome != "enabled":
        print("qmd_refresh_check: not running (%s)" % outcome)
    return 0 if outcome == "enabled" else 1


COLLECTION = re.compile(r"^(\S+) \(qmd://[^)]*\)(?: \[excluded\])?\s*$")   # qmd prints " [excluded]" after a collection with includeByDefault: false
FILES = re.compile(r"^\s+Files:\s+(\d+)\b")
OPTIONAL_SOURCES = {
    "cursor-sessions": (".cursor/projects",),
    "antigravity-sessions": (".gemini/antigravity-cli/brain", ".t3/userdata/providers/antigravity"),
}


def absent_optional_collections(home=None):
    """Optional session collections whose local source directories do not exist on this host."""
    base = Path(home) if home is not None else Path(os.path.expanduser("~"))
    return {name for name, rels in OPTIONAL_SOURCES.items() if not any((base / rel).is_dir() for rel in rels)}


def parse_collections(text):
    counts, current = {}, None
    for line in text.splitlines():
        m = COLLECTION.match(line)
        if m:
            current = m.group(1)
            continue
        m = FILES.match(line)
        if m and current:
            counts[current] = int(m.group(1))
            current = None
    return counts


def cmd_collections():
    t0 = time.monotonic()
    allow = {x.strip() for x in os.environ.get("QMD_COLLECTIONS_ALLOW_EMPTY", "").split(",") if x.strip()}
    allow |= absent_optional_collections()
    counts, outcome, rc = {}, "error", 1
    try:
        p = subprocess.run([os.environ.get("QMD_BIN") or "qmd", "collection", "list"], capture_output=True, text=True, timeout=300, stdin=subprocess.DEVNULL)
        if p.returncode != 0:
            print("qmd_refresh_check: qmd collection list failed (%d): %s" % (p.returncode, p.stderr.strip()[:200]), file=sys.stderr)
        else:
            counts = parse_collections(p.stdout)
            if not counts:
                outcome = "unparseable"
                print("qmd_refresh_check: no collections found in qmd's output", file=sys.stderr)
            else:
                for name, n in counts.items():
                    print("collection=%s files=%d" % (name, n))
                empty = sorted(n for n, c in counts.items() if c == 0 and n not in allow)
                outcome = "empty" if empty else "pass"
                rc = 1 if empty else 0
                if empty:
                    print("qmd_refresh_check: empty collections: %s" % ", ".join(empty), file=sys.stderr)
    except (OSError, subprocess.TimeoutExpired) as e:
        print("qmd_refresh_check: could not run qmd: %s" % e, file=sys.stderr)
    empty = sorted(n for n, c in counts.items() if c == 0 and n not in allow)
    record("collection-counts.jsonl", {"action": "collections-check", "outcome": outcome, "total": len(counts), "empty": empty,
                                       "counts": counts, "duration_ms": int((time.monotonic() - t0) * 1000)})
    return rc


def main(argv):
    if len(argv) != 2 or argv[1] not in ("enabled", "collections"):
        print(__doc__.split("\n\n")[0], file=sys.stderr)
        return 2
    return cmd_enabled() if argv[1] == "enabled" else cmd_collections()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
