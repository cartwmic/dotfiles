"""plane_sync_runlog: the run log, the failure streaks and the run lock of plane-sync.

One JSON line per run goes to $PLANE_SYNC_LOG, else $XDG_STATE_HOME/agent-ops/plane-sync.jsonl (default ~/.local/state/agent-ops/plane-sync.jsonl). A failure to
write never changes the outcome. A line holds counts, ids, error classes and a git sha: never a title, a body, a token or an email.

Part outcomes (a part is a source or `check`):
  ok                   complete pass, no error                                       exit 0   resets the part's failure streak
  budget-stop          the run budget or a second 429 ended the pass, writes made    exit 0   no streak change (progress)
  partial-fetch        an upstream fetch or lookup was incomplete                    exit 1   counts in the streak
  failed               auth, project-missing, secret-unavailable, no-progress, ...   exit 1   counts in the streak
  skipped-disabled | skipped-locked | skipped-unconfigured | skipped-cadence | skipped-budget   not attempted   exit 0   ignored
  refused              argparse error                                                exit 2   ignored
A budget stop with zero writes is `failed` (error_class no-progress or rate-limited), never `budget-stop`.
"""
import fcntl
import json
import os
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

FAILURES = ("failed", "partial-fetch")
TAIL_BYTES = 4 * 1024 * 1024


def state_dir():
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "agent-ops"


def log_path():
    return Path(os.environ.get("PLANE_SYNC_LOG") or state_dir() / "plane-sync.jsonl")


def lock_path():
    return Path(os.environ.get("PLANE_SYNC_LOCK") or state_dir() / "plane-sync.lock")


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def append(record):
    try:
        path = log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as handle:
            handle.write(json.dumps(record, sort_keys=False) + "\n")
    except OSError:
        pass


def tail():
    """The parsed lines of the log, newest first (the last 4 MiB only). Unparseable lines are skipped."""
    path = log_path()
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - TAIL_BYTES))
            raw = handle.read().decode("utf-8", "replace")
    except OSError:
        return []
    lines = []
    for text in raw.splitlines():
        try:
            record = json.loads(text)
        except ValueError:
            continue
        if isinstance(record, dict):
            lines.append(record)
    lines.reverse()
    return lines


def part_entries(part, lines=None):
    """Newest-first entries for one part: a manual run's own line (command == part) or the part inside an `all` line. Dry runs, probes and unattempted runs are not entries."""
    for line in lines if lines is not None else tail():
        if line.get("dry_run") or line.get("probe"):
            continue
        if line.get("command") == part:
            yield line
        elif line.get("command") == "all" and isinstance(line.get("parts"), dict) and part in line["parts"]:
            entry = dict(line["parts"][part])
            entry.setdefault("ts", line.get("ts"))
            yield entry


def streak(part, lines=None):
    """Failures in a row for one part, newest first, reset by an `ok`. Skips, refusals and budget stops with progress are ignored."""
    count = 0
    for entry in part_entries(part, lines):
        outcome = entry.get("outcome")
        if outcome == "ok":
            break
        if outcome in FAILURES:
            count += 1
    return count


def last_attempt(part, lines=None):
    """The newest entry of the part whose outcome is not `skipped-*` (an attempt of any other outcome), or None."""
    for entry in part_entries(part, lines):
        if not str(entry.get("outcome", "")).startswith("skipped-") and entry.get("outcome") != "refused":
            return entry
    return None


def fetch_failure_streak(lines=None):
    """Knowledge attempts in a row (newest first) that ended with a failed `git fetch`."""
    count = 0
    for entry in part_entries("knowledge", lines):
        if str(entry.get("outcome", "")).startswith("skipped-") or entry.get("outcome") == "refused":
            continue
        if entry.get("fetch_failed"):
            count += 1
        else:
            break
    return count


def seconds_since(ts):
    try:
        then = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None
    return (datetime.now(timezone.utc) - then).total_seconds()


@contextmanager
def run_lock():
    """Non-blocking flock; yields True when this run holds it, False when another run does."""
    path = lock_path()
    handle = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(path, "a")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True
    except OSError:
        yield True  # a lock that cannot be made must not stop the sync; the idempotent keys still hold
    finally:
        if handle is not None:
            handle.close()


def monotonic():
    return time.monotonic()
