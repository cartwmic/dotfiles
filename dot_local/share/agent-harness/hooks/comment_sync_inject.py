#!/usr/bin/env python3
"""UserPromptSubmit hook (personal profile only): puts unread owner comments and page edits in front of the agent at the start of each turn.

It runs `comment-sync check-all --cwd <the hook's cwd>` (dot_local/bin/executable_comment-sync) and hands what that prints to Claude Code as `additionalContext`.
The targets are the ones the folder's git toplevel has registered (`comment-sync check|ack|record|watch` register one) and the pull request of the checked-out branch,
which check-all finds itself, so a PR the owner commented on is seen on the next turn even when nobody has run `check` on it yet.

It never injects nothing on a failure: a missing comment-sync, an exit that is not 0, 1 or 3, a crash or a run past the budget becomes one line
"comment-sync could not check: <reason>" in the context. Nothing watched and nothing to say: no output at all (and no network call: check-all makes none).
It always exits 0 (a turn is never blocked here; the write-time gate is hooks/comment_sync_gate.py). It reads only the hook's JSON on stdin (`cwd`).

Environment (the tests use these): COMMENT_SYNC_BIN (another comment-sync command; default ~/.local/bin/comment-sync), COMMENT_SYNC_BUDGET (seconds, default 8),
COMMENT_SYNC_LOG (another log file). Log: one JSON line per run in ~/.local/state/agent-harness/comment-sync.jsonl, `script` comment_sync_inject, outcome
`silent`, `injected` or `failed`, duration in milliseconds and the reason; never a comment's text.
"""
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HEADER = ("comment-sync: the owner has written since you last read. Read this before you act; answer it, then run `comment-sync ack` with the same target"
          " (a page edit is acked the same way: `comment-sync ack --plane-page PROJECT:PAGE_ID`).")


def log(outcome, started, error=None):
    path = Path(os.environ.get("COMMENT_SYNC_LOG") or Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "agent-harness/comment-sync.jsonl")
    record = {"ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "script": "comment_sync_inject", "command": "inject", "outcome": outcome,
              "duration_ms": round((time.monotonic() - started) * 1000), "error": error}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as handle:
            handle.write(json.dumps(record) + "\n")
    except OSError:
        pass


def hook_cwd(raw):
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    cwd = data.get("cwd") if isinstance(data, dict) else None
    return cwd if isinstance(cwd, str) and cwd else None


def collect(cwd):
    """(text to inject or '', outcome, reason)."""
    binary = os.environ.get("COMMENT_SYNC_BIN") or os.path.expanduser("~/.local/bin/comment-sync")
    if not os.access(binary, os.X_OK):
        return "comment-sync could not check: %s is not installed, so unread comments cannot be seen" % binary, "failed", "comment-sync missing"
    try:
        budget = float(os.environ.get("COMMENT_SYNC_BUDGET") or 8)
    except ValueError:
        budget = 8.0
    try:
        done = subprocess.run([binary, "check-all", "--cwd", cwd, "--timeout", str(budget)], capture_output=True, text=True, timeout=budget + 4, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return "comment-sync could not check: it did not answer within %g seconds" % (budget + 4), "failed", "timeout"
    except OSError as exc:
        return "comment-sync could not check: it could not be run (%s)" % type(exc).__name__, "failed", type(exc).__name__
    text = done.stdout.strip()
    if done.returncode in (0, 1, 3):
        if done.returncode == 3 and not text:
            return "comment-sync could not check: a watched target failed and gave no reason", "failed", "exit 3"
        return text, ("injected" if text else "silent") if done.returncode != 3 else "failed", ("exit 3" if done.returncode == 3 else None)
    reason = (done.stderr.strip().splitlines() or ["no message"])[-1][:200]
    return "comment-sync could not check: it exited %d (%s)" % (done.returncode, reason), "failed", "exit %d" % done.returncode


def main():
    started = time.monotonic()
    try:
        raw = sys.stdin.read()
    except OSError:
        raw = ""
    try:
        text, outcome, reason = collect(hook_cwd(raw) or os.getcwd())
    except Exception as exc:  # the hook must say so, not vanish
        text, outcome, reason = "comment-sync could not check: the hook failed (%s)" % type(exc).__name__, "failed", type(exc).__name__
    log(outcome, started, reason)
    if text:
        json.dump({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": HEADER + "\n" + text}}, sys.stdout)
        sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
