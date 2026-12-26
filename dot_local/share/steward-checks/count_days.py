"""Counts of this computer's last N days: one line of JSON, then `CHECK` and the first 16 characters of its sha256.

The look-back jobs send this text to each linked computer in a helper's brief (workflow_clients/look-back.ts), because our files are older there or not there at all.
So it is one file, standard library only, run with `python3 -I`. It prints counts, dates and the names of rules, jobs, apps and errors: never a command, a message, a title or a reason.
What a row means is the same as in mistakes-report/process_week.py.
"""
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

DAYS = int(sys.argv[1])
NOW = datetime.now(timezone.utc)
SINCE = NOW - timedelta(days=DAYS)
HOME = Path.home()
STATE = Path(os.environ.get("XDG_STATE_HOME") or HOME / ".local/state")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:-]{0,60}")
logs, missing, failed = {}, [], {}
refused, small, scheduled, landings, runs = Counter(), defaultdict(lambda: {"calls": 0, "refused": 0, "usd": 0}), defaultdict(Counter), Counter(), defaultdict(Counter)


def name(value):
    return value if isinstance(value, str) and NAME.fullmatch(value) else "other"


def text(row, key):
    if not isinstance(row.get(key), (str, type(None))):
        raise ValueError(key)
    return row.get(key) or ""


def when(value):
    t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def guard(r):
    if text(r, "action") in ("refuse", "deny"):
        refused[name(text(r, "rule").split(":")[0] or text(r, "door"))] += 1


def check(r):
    action, outcome = text(r, "action"), text(r, "outcome")
    if action in ("mode", "bench", "prepare-rollback", "eval-bridge") or text(r, "rule") == "all" or outcome.startswith("skipped-") or r.get("by_hand"):
        return
    row = small[name(text(r, "rule") or {"triage": "watchdog-triage"}.get(action, action))]
    row["calls"] += 1
    row["refused"] += outcome == "refused"
    row["usd"] += r.get("cost_usd") or 0


def job(r):
    # A run writes one row for its result; the rows for its model, its cost, a saved thread and the answer to its card are not runs.
    if text(r, "action") == "scheduled-run" and not text(r, "outcome").startswith(("skipped-", "flag-", "thread-saved", "model-chosen", "run-cost")):
        scheduled[name(r.get("workflow"))][name(r.get("outcome"))] += 1


def landing(r):
    if text(r, "action") in ("land", "owner-override") and text(r, "stage") == "result":
        landings["refused" if text(r, "outcome") == "refused" else "landed"] += 1


def public(r):
    refused["public-text-check"] += text(r, "outcome") == "refused"


def read(plain, file, count):
    """Count the rows of one log. A row that cannot be read is skipped; it has no time, so it lies in these days when no older good row comes after it."""
    try:
        lines = open(STATE / file, encoding="utf-8", errors="replace")
    except FileNotFoundError:
        missing.append(plain)
        return
    except OSError as err:
        failed[plain] = type(err).__name__
        return
    rows, skipped, last = 0, 0, ""
    with lines:
        for line in lines:
            try:
                r = json.loads(line)
                t = when(r.get("ts") or r["utc"])
                if t > NOW + timedelta(hours=1):
                    raise ValueError("a time that has not come yet")
                last = max(last, t.astimezone(timezone.utc).isoformat()[:16])
                if t < SINCE:
                    skipped = 0
                    continue
                count(r)
                rows += 1
            except (ValueError, TypeError, KeyError, AttributeError):
                skipped += 1
    logs[plain] = {"rows": rows, "last": last, "skipped": skipped}


def read_t3():
    db = Path(os.environ.get("T3CODE_HOME") or HOME / ".t3") / "userdata/statev2.sqlite"
    if not db.exists():
        return missing.append("T3 runs")
    since = SINCE.strftime("%Y-%m-%dT%H:%M:%S")
    try:
        c = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=5)
        stop = time.monotonic() + 25
        c.set_progress_handler(lambda: time.monotonic() > stop, 10000)
        for app, status, n in c.execute("select r.provider_instance_id, r.status, count(*) from orchestration_v2_projection_threads t cross join orchestration_v2_projection_runs r "
                                        "on r.thread_id = t.thread_id where t.updated_at >= ? and r.requested_at >= ? group by 1, 2", (since, since)).fetchall():
            runs[name(app)][name(status)] += n
    except sqlite3.Error as err:
        failed["T3 runs"] = type(err).__name__


def read_sessions():
    """Failed tool calls in Claude Code's session files. A result counts once: the files repeat rows, and hold copies of resumed sessions."""
    folder, seen = HOME / ".claude/projects", set()
    if not folder.is_dir():
        missing.append("Claude session files")
    for path in folder.glob("**/*.jsonl"):
        try:
            if path.stat().st_mtime < SINCE.timestamp():
                continue
            with open(path, "rb") as lines:
                for line in lines:
                    if b'"is_error":true' not in line:
                        continue
                    try:
                        r = json.loads(line)
                        if when(r["timestamp"]) >= SINCE:
                            seen.update(b["tool_use_id"] for b in r["message"]["content"] if isinstance(b, dict) and b.get("is_error"))
                    except (ValueError, TypeError, KeyError, AttributeError):
                        continue
        except FileNotFoundError:         # a session file can go while this reads
            continue
        except OSError as err:
            failed["Claude session files"] = type(err).__name__
    return len(seen)


read("refused actions", "agent-harness/guard.jsonl", guard)
read("small-model checks", "agent-ops/agent-check.jsonl", check)
read("scheduled runs", "agent-ops/workflows.jsonl", job)
read("landings", "coordinator/actions.jsonl", landing)
read("public-text checks", "public-text-check/log.jsonl", public)
read_t3()
out = {"days": DAYS, "from": SINCE.isoformat()[:16], "to": NOW.isoformat()[:16], "program": hashlib.sha256(Path(__file__).read_bytes().strip()).hexdigest()[:16],
       "failed_tool_calls": read_sessions(), "logs": logs, "missing": missing, "failed": failed, "refused": +refused, "small_models": {rule: {**row, "usd": round(row["usd"], 4)} for rule, row in small.items()}, "scheduled": scheduled,
       "landed": landings["landed"], "landings_refused": landings["refused"], "t3_runs": runs}
line = json.dumps(out, separators=(",", ":"), sort_keys=True)
print(line)
print("CHECK", hashlib.sha256(line.encode()).hexdigest()[:16])
