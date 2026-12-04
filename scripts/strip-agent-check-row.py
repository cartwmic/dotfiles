#!/usr/bin/env python3
"""strip-agent-check-row.py --id ID [--log PATH] [--dry-run] [--reason TEXT]: remove one synthetic row from agent-check.jsonl.

Why: a test left a synthetic row in the live action log (the triage row f19fbb6e6112). The log is append-only and is the measure of every agent-check
rate, so one fake row skews them. This removes exactly that row and nothing else.

Steps: (1) read the log; refuse unless exactly one row has `action_id` ID; (2) copy it to `<log>.bak-<utc>`; (3) write every other row, byte for byte,
to a temp file in the log's own directory; (4) re-stat the log and copy any bytes appended since the read; (5) `os.replace` the temp file over the log.
`--dry-run` does steps (1) only, prints what it would do, and writes nothing (no backup, no record). `--log` defaults to the state chain the CLI uses:
AGENT_OPS_LOG, else <state dir>/agent-check.jsonl (AGENT_OPS_STATE_DIR, else XDG_STATE_HOME/agent-ops, else ~/.local/state/agent-ops).

Record (design-principles §14): one JSON line per run (not a dry run) in <state dir>/agent-check-adapter.jsonl:
{ts, adapter: "strip-agent-check-row", action: "log-strip", outcome (stripped|refused), removed_action_id, rows_before, rows_after, reason}.
Never written to agent-check.jsonl itself, so the log's line count falls by exactly one.

Residual race, accepted: appenders do not lock. A row appended between the final re-stat and `os.replace` (milliseconds) goes to the old file and is lost.
The backup holds it, and the window is far shorter than the interval between the hooks that append.

Exit 0 stripped (or dry-run found exactly one); 1 refused (no match, more than one match, log truncated meanwhile); 2 bad arguments or an unreadable log.
"""
import argparse
import json
import os
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ADAPTER = "strip-agent-check-row"


def state_dir():
    env = os.environ.get("AGENT_OPS_STATE_DIR")
    if env:
        return Path(env)
    return Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state"))) / "agent-ops"


def default_log():
    env = os.environ.get("AGENT_OPS_LOG")
    return Path(env) if env else state_dir() / "agent-check.jsonl"


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")


class Refused(Exception):
    pass


def _matches(line, action_id):
    try:
        obj = json.loads(line)
    except ValueError:
        return False
    return isinstance(obj, dict) and obj.get("action_id") == action_id


def _count_rows(data):
    return sum(1 for line in data.splitlines() if line.strip())


def strip(log, action_id, *, dry_run=False, after_read=None, now=utc_now):
    """Remove the one row whose action_id is `action_id` from `log`. Returns {rows_before, rows_after, backup}.

    `after_read` (tests) is called after the log was read and the temp file written, before the re-stat: the place a concurrent append can land."""
    data = Path(log).read_bytes()
    lines = data.splitlines(keepends=True)
    hits = [i for i, line in enumerate(lines) if _matches(line, action_id)]
    if len(hits) != 1:
        raise Refused(f"{len(hits)} rows have action_id {action_id}; need exactly 1")
    rows_before = _count_rows(data)
    if dry_run:
        return {"rows_before": rows_before, "rows_after": rows_before - 1, "backup": None}
    size = len(data)
    backup = Path(f"{log}.bak-{now().replace(':', '').replace('+0000', 'Z')}")
    shutil.copy2(log, backup)
    kept = b"".join(line for i, line in enumerate(lines) if i != hits[0])
    fd, tmp_name = tempfile.mkstemp(dir=Path(log).parent, prefix=f".{Path(log).name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(kept)
            if after_read:
                after_read()
            now_size = os.stat(log).st_size
            if now_size < size:
                raise Refused("the log shrank while it was being read; nothing changed")
            if now_size > size:  # rows appended since the read: keep them
                with open(log, "rb") as src:
                    src.seek(size)
                    appended = src.read()
                fh.write(appended)
                kept += appended
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, os.stat(log).st_mode & 0o7777)
        os.replace(tmp_name, log)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return {"rows_before": rows_before, "rows_after": _count_rows(kept), "backup": str(backup)}


def record(entry):
    path = state_dir() / "agent-check-adapter.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, separators=(",", ":")) + "\n")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Remove one row (by action_id) from agent-check.jsonl.")
    ap.add_argument("--id", required=True, help="action_id of the row to remove")
    ap.add_argument("--log", type=Path, default=None, help="the action log (default: the agent-check state chain)")
    ap.add_argument("--dry-run", action="store_true", help="check that exactly one row matches; change and record nothing")
    ap.add_argument("--reason", default="synthetic test row", help="why the row is removed (recorded)")
    args = ap.parse_args(argv)
    log = args.log or default_log()
    try:
        log.stat()
    except OSError as exc:
        print(f"strip-agent-check-row: cannot read {log}: {exc}", file=sys.stderr)
        return 2
    base = {"ts": utc_now(), "adapter": ADAPTER, "action": "log-strip", "removed_action_id": args.id, "reason": args.reason}
    try:
        result = strip(log, args.id, dry_run=args.dry_run)
    except Refused as exc:
        if not args.dry_run:
            record({**base, "outcome": "refused", "rows_before": None, "rows_after": None, "detail": str(exc)})
        print(f"strip-agent-check-row: refused: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"strip-agent-check-row: {exc}", file=sys.stderr)
        return 2
    if args.dry_run:
        print(f"dry run: would remove 1 of {result['rows_before']} rows ({args.id}); nothing written")
        return 0
    record({**base, "outcome": "stripped", "rows_before": result["rows_before"], "rows_after": result["rows_after"]})
    print(f"removed {args.id}: {result['rows_before']} -> {result['rows_after']} rows; backup {result['backup']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
