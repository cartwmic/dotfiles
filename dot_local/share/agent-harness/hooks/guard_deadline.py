"""What happens when a check on an agent's tool call runs out of time: the call is refused, in the same words everywhere, and one line goes to the guard log.

The three checks (refuse_pattern_kill.py, browse_only_hook.py, shartifact_vouch_gate.py) call `arm` before anything else. The adapters that run a check for another
harness (Cursor, Antigravity, vouch_adapter.py) have a longer limit of their own, for a check that is slow to start, and call `expired` when it runs out. Pi's
extensions say and log the same in refuse-pattern-kill/timed-out.ts. Limits, inner to outer: agent-harness README, "When a check runs out of time".

Log line, in ~/.local/state/agent-harness/guard.jsonl (AGENT_HARNESS_GUARD_LOG names another file):
    {"ts": UTC ISO, "action": "refuse", "rule": "timed-out", "check": which check, "limit": "check" or the adapter's harness, "timed_out_s": its limit in seconds}
Every refusal for running out of time has `timed_out_s`, the merge lookup of refuse_pattern_kill.py too, so counting that field counts them all.
"""
import datetime
import json
import os
import signal


def refusal(check, seconds):
    """The text for the agent. Pi's extension passes a refusal on only when it holds "refused in agent sessions"."""
    return ("refused in agent sessions: the %s did not finish in %g seconds, so this call was not checked and did not run. Run it once more. "
            "If it is refused again, stop and tell your lead: the check is hanging on this computer." % (check, seconds))


def log(check, seconds, limit):
    """One line in the guard log. A write that fails is ignored: the call is refused either way."""
    try:
        path = os.environ.get("AGENT_HARNESS_GUARD_LOG") or os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "agent-harness", "guard.jsonl")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        record = {"ts": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"), "action": "refuse", "rule": "timed-out", "check": check, "limit": limit, "timed_out_s": seconds}
        with open(path, "a") as handle:
            handle.write(json.dumps(record) + "\n")
    except OSError:
        pass


def expired(check, seconds, harness):
    """For an adapter whose own limit ran out: write the log line and return the refusal text."""
    log(check, seconds, harness)
    return refusal(check, seconds)


def arm(check, seconds):
    """Refuse the call (exit 2, the reason on stderr) if this process is still running in `seconds`. Uses an alarm, which macOS has too (it has no `timeout` program).
    The answer goes out before the log line, so a disk that hangs cannot hold it back. os._exit skips every `except` and cleanup in the hanging check."""
    def on_alarm(signum, frame):
        try:
            try:
                os.write(2, (refusal(check, seconds) + "\n").encode())
            finally:
                log(check, seconds, "check")
        finally:  # whatever fails above, or the hanging check could catch it and let the call through
            os._exit(2)

    signal.signal(signal.SIGALRM, on_alarm)
    signal.setitimer(signal.ITIMER_REAL, seconds)
