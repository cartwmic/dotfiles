#!/usr/bin/env python3
"""Send the agent pod a cut-down copy of this desktop's landing log, so the Monday page (process_week.py, which runs there) can count merges and reviews.

    copy_landing_log.py [--dry-run]        --dry-run contacts nothing and prints counts and field names, never a value

Reads ~/.local/state/coordinator/actions.jsonl and replaces ~/omarchy-state/coordinator/actions.jsonl on the pod. landing-log-copy.timer runs it once a day.
Only what KEEP, fields() and SHAPES name leaves this machine; everything else, free text above all, is left out by default.
Each run adds a line to ~/.local/state/agent-ops/landing-log-copy.jsonl. Exit: 0 sent, 1 failed, 69 pod unreachable; the pod then keeps its old copy.
The pod is reached as agent-session-copy reaches it, with the same AGENT_SESSION_COPY_* settings.
"""
import argparse
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

STATE = Path.home() / ".local/state"
SOURCE, RUNS = STATE / "coordinator/actions.jsonl", STATE / "agent-ops/landing-log-copy.jsonl"
KUBECTL = os.environ.get("AGENT_SESSION_COPY_KUBECTL") or str(Path.home() / "git/cartwmic-homelab-v2/scripts/agent-host/kubectl.sh")
NAMESPACE = os.environ.get("AGENT_SESSION_COPY_NAMESPACE") or "agent-host"
TARGET = os.environ.get("AGENT_SESSION_COPY_TARGET") or "deploy/agent-host"
CONTAINER = os.environ.get("AGENT_SESSION_COPY_CONTAINER") or "t3"

# action/stage -> the outcomes that are copied: the rows the page reads. A test asks that the page knows each one (LANDED in process_week.py).
STEP = ("ok", "refused")
KEEP = {"land/load": (*STEP, "started"), "land/flag": (*STEP, "checked", "abstain"), "land/review": (*STEP, "written", "cache-miss", "reused"), "land/adjudication": STEP,
        "land/compose": (*STEP, "tested"), "land/merge": (*STEP, "sending"), "land/cleanup": (*STEP, "deleted", "failed"), "land/land": STEP, "land/after-merge": STEP,
        "land/result": ("merged", "refused"), "owner-override/result": ("approved",), "flag-ruling/review": ("confirmed-new", "duplicate", "dismissed"),
        "review/load": STEP, "review/hint": (*STEP, "checked", "abstain"), "review/review": (*STEP, "recorded", "incomplete", "unchanged"), "review/finish": STEP,
        "review/result": ("reviewed", "incomplete", "refused", "failed", "cancelled")}
ACTIONS = {kind.split("/")[0] for kind in KEEP}
FAILED_STAGES = ("load", "review", "adjudication", "compose", "merge")


def matches(pattern):
    return lambda v: isinstance(v, str) and re.fullmatch(pattern, v) is not None


def whole(v):
    return type(v) is int and v >= 0          # type(), because True is an int too


ident = matches(r"[0-9a-f]{8}(-?[0-9a-f]{4}){3}-?[0-9a-f]{12}|unknown")          # a uuid with or without dashes; land writes "unknown" for a run it cannot name
SHAPES = {"ts": matches(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?(Z|[+-][0-9]{2}:[0-9]{2})"), "run": ident, "change_id": ident, "card": ident,
          "repo": matches(r"[A-Za-z0-9._-]{1,40}/[A-Za-z0-9._-]{1,100}"), "merge_sha": matches(r"[0-9a-f]{40}"), "pr": whole, "duration_ms": whole, "round": whole, "id": matches(r"[A-Z][0-9]{1,4}"),
          "prs": lambda v: isinstance(v, list) and all(map(whole, v)), "positive": lambda v: type(v) is bool,
          "cost_usd": lambda v: type(v) in (int, float) and math.isfinite(v) and v >= 0}
SPARE = ("change_id", "cost_usd")             # the page can count the row without these


def fields(action, stage, outcome):
    """The fields with a shape that this kind of row keeps."""
    return ["ts", "run", "change_id", "repo", "duration_ms", *(["pr", "round"] if action == "review" else ["prs"]), *(["pr"] if (action, stage) == ("land", "review") else []),
            *(["pr", "id"] if action == "flag-ruling" else []), *(["cost_usd"] if (action, stage) == ("land", "flag") else []),
            *(["merge_sha"] if outcome in ("merged", "approved") else []), *(["card"] if action == "owner-override" else []), *(["cost_usd", "positive"] if (action, stage) == ("review", "hint") else [])]


def cut(row):
    """The copy of one row, or None when it is not to be sent. A field that is missing stays missing: the page says so. One with a wrong shape
    is left out if the page can do without it; otherwise the row goes, because the page would not count the full row either."""
    action, stage, outcome = (row.get(k) for k in ("action", "stage", "outcome"))
    if outcome not in KEEP.get("%s/%s" % (action, stage), ()):
        return None
    out = {"action": action, "stage": stage, "outcome": outcome}
    for name in fields(action, stage, outcome):
        value = row.get(name)
        if value is None:
            continue
        if SHAPES[name](value):
            out[name] = value
        elif name not in SPARE:
            return None
    if action != "review" and row.get("failed_stage"):
        out["failed_stage"] = row["failed_stage"] if row["failed_stage"] in FAILED_STAGES else "other"
    if action == "owner-override" and isinstance(row.get("reason"), str) and row["reason"].strip():
        out["reason"] = "given"               # that there is one, never its text
    return out


def build(lines):
    """-> (the rows to send, how many lines were dropped). Rows of other actions, or of none, are neither."""
    kept, dropped = [], 0
    for line in lines:
        try:
            row = json.loads(line)
            if row.get("action") not in ACTIONS:
                continue
            row = cut(row)
        except (ValueError, TypeError, AttributeError, RecursionError):
            row = None
        if row:
            kept.append(row)
        else:
            dropped += 1
    return kept, dropped


# $1: the sha256 of the copy. A stream that was cut off fails the check, and the old copy stays. "reached" and "copied" tell the sender how far it got.
REMOTE = """set -eu
echo reached
umask 077
dir=$HOME/omarchy-state/coordinator
mkdir -p "$dir"
new=$(mktemp "$dir/.actions.XXXXXX")
trap 'rm -f "$new"' EXIT
trap 'exit 1' HUP INT TERM
cat >"$new"
[ "$(sha256sum <"$new" | cut -d' ' -f1)" = "$1" ] || { echo checksum; exit 1; }
mv -f "$new" "$dir/actions.jsonl"
echo copied"""


def send(data):
    """-> (outcome, error). timeout ends kubectl.sh with TERM, so that it still deletes its key file. What kubectl says goes to the journal, not to the run log."""
    if not os.path.isfile(KUBECTL):
        return "failed", "the homelab repo's kubectl.sh is not there"
    done = subprocess.run(["timeout", "-k", "30", "180", "sh", KUBECTL, "-n", NAMESPACE, "exec", "-i", TARGET, "-c", CONTAINER, "--",
                           "timeout", "-k", "5", "90", "sh", "-c", REMOTE, "sh", hashlib.sha256(data).hexdigest()], input=data, stdout=subprocess.PIPE)
    said = done.stdout.split()
    if b"reached" not in said:
        return "unreachable", "the pod did not answer (exit %d)" % done.returncode
    if b"checksum" in said:
        return "failed", "the pod got something else than was sent"
    if done.returncode or b"copied" not in said:
        return "failed", "the copy did not finish (exit %d)" % done.returncode
    return "ok", ""


def main():
    ap = argparse.ArgumentParser(description="Send the agent pod a cut-down copy of the landing log.")
    ap.add_argument("--dry-run", action="store_true", help="contact nothing; print counts and field names")
    dry_run, start = ap.parse_args().dry_run, time.monotonic()
    kept, dropped, data = [], 0, b""
    try:
        with open(SOURCE, "rb") as log:
            kept, dropped = build(log)
        data = "".join(json.dumps(row) + "\n" for row in kept).encode()
        outcome, error = ("failed", "no row to send") if not kept else ("ok", "") if dry_run else send(data)
    except OSError as e:
        outcome, error = "failed", "cannot read the landing log or start the copy (%s)" % type(e).__name__
    if dry_run:
        for action, n in sorted(Counter(row["action"] for row in kept).items()):
            print("%s: %d rows kept" % (action, n))
        print("%d dropped, %d bytes\nfields: %s" % (dropped, len(data), ", ".join(sorted({name for row in kept for name in row}))))
    RUNS.parent.mkdir(parents=True, exist_ok=True)
    with open(RUNS, "a") as log:
        log.write(json.dumps({"ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "outcome": outcome, "dry_run": dry_run, "rows": len(kept), "dropped": dropped,
                              "bytes": len(data), "seconds": round(time.monotonic() - start, 1), "error": error}) + "\n")
    if error:
        print("copy_landing_log: %s: %s" % (outcome, error), file=sys.stderr)
    return {"ok": 0, "unreachable": 69}.get(outcome, 1)


if __name__ == "__main__":
    sys.exit(main())
