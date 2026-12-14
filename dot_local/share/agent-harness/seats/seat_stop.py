#!/usr/bin/env python3
"""Seat stop: the turn-end rules for the builder and lead seats, in each harness's shape. It never traps a stop: any fault allows.

Use: python3 -I seat_stop.py --harness claude|antigravity|codex [args for the lead hook] (the stop payload on stdin; seat from COORDINATOR_SEAT).
Builder: hooks/stop_running_jobs.py (refuses while this thread's jobs run). Lead: hooks/lead_turn_end.py with the passed args.
Other seats: allow. Claude: refuse is exit 2 with the reason on stderr; allow is exit 0.
Antigravity: it acts only on hookEventName Stop with terminationReason NO_TOOL_CALL; refuse is {"decision":"continue","reason":...} on stdout, exit 0;
allow is {} and exit 0. continuationActive or executionNum > 0 is passed to the hook as stop_hook_active.
Codex: builder only, and T3_SEAT and COORDINATOR_SEAT must both be set and name the same seat (else allow). A refusal is exit 2 with the reason
on stderr and nothing on stdout; a stop that stands is exit 0 and silent (the probe's observed shape). Only hookEventName Stop is judged, and
stop_hook_active goes to the hook as a bool. The log gets a fixed code and counts, never the hook's reason, which carries raw job commands.
A hook fault allows the stop and is logged as its own kind, stop_fault.
Log: one JSON line to the seat guard's log (kind "stop"). A policy that does not check allows with reason policy_problem.
"""
import sys

sys.dont_write_bytecode = sys.pycache_prefix is None  # bytecode is written only under the hook's -X pycache_prefix (outside the deployed folder)

import json
import os
import subprocess
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
HOOKS = os.path.join(os.path.dirname(HERE), "hooks")  # the repo's dot_local/share/agent-harness/hooks, or the deployed one


def read_payload():
    try:
        data = json.loads(sys.stdin.read() if not sys.stdin.isatty() else "")
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def antigravity_turn_end(payload):
    return payload.get("hookEventName") == "Stop" and payload.get("terminationReason") == "NO_TOOL_CALL"


def load_policy():
    """This folder's seats.json, checked. Raises when it does not load or does not check."""
    import seat_policy
    return seat_policy.check(seat_policy.load(os.path.join(HERE, "seats.json")))  # this folder's file, whichever kernel loaded


def run_hook(script, args, payload):
    """(status, code, stderr) for one hook run: "refuse" on exit 2, "allow" on exit 0, and "fault" otherwise (a missing script, a crash,
    a timeout or any other exit), with a fixed code for the fault."""
    if not os.path.isfile(script):
        return "fault", "hook_missing", ""
    try:
        result = subprocess.run([sys.executable, "-I", script] + list(args), input=json.dumps(payload), capture_output=True, text=True, timeout=60)
    except Exception:
        return "fault", "hook_error", ""
    if result.returncode == 2:
        return "refuse", "", result.stderr
    if result.returncode == 0:
        return "allow", "", ""
    return "fault", "hook_exit_%d" % result.returncode, ""


def hook_refusal(script, args, payload):
    """(refused, reason) for one hook run. Only exit 2 is a refusal; any other exit, a timeout or a missing script allows."""
    status, _, stderr = run_hook(script, args, payload)
    if status == "refuse":
        return True, (stderr.strip() or "turn end refused")
    return False, ""


def decide(harness, seat, args, payload):
    """(outcome, resolved seat, reason) with outcome "refuse" or "allow"."""
    import seat_policy
    try:
        policy = load_policy()
    except Exception as error:
        return "allow", None, "policy_problem: %s" % type(error).__name__
    resolved = seat_policy.resolve_seat(policy, seat)
    if resolved is None:
        return "allow", None, "unknown_seat: %r is not a seat" % seat
    if harness == "antigravity":
        if not antigravity_turn_end(payload):
            return "allow", resolved, "not_turn_end: hookEventName/terminationReason is not Stop/NO_TOOL_CALL"
        payload = dict(payload, stop_hook_active=bool(payload.get("continuationActive") or (payload.get("executionNum") or 0) > 0))
    if resolved == "builder":
        refused, reason = hook_refusal(os.path.join(HOOKS, "stop_running_jobs.py"), [], payload)
    elif resolved == "lead":
        refused, reason = hook_refusal(os.path.join(HOOKS, "lead_turn_end.py"), args, payload)
    else:
        return "allow", resolved, "no turn-end rule for %s" % resolved
    return ("refuse", resolved, reason) if refused else ("allow", resolved, "turn end stands")


def decide_codex(seat, t3_seat, payload):
    """Codex, builder only: (outcome, resolved seat, code, count, text). The code is a fixed word for the log. The text is the hook's reason,
    shown on stderr and never logged. outcome is "refuse", "allow" or "fault" (a fault allows the stop and is logged as a fault)."""
    import seat_policy
    try:
        policy = load_policy()
    except Exception:
        return "allow", None, "policy_problem", 0, ""
    if not isinstance(payload, dict) or payload.get("hook_event_name") != "Stop":
        return "allow", None, "not_stop_event", 0, ""
    resolved = seat_policy.resolve_seat(policy, seat)
    if resolved is None:
        return "allow", None, "unknown_seat", 0, ""
    if not t3_seat:
        return "allow", resolved, "seat_missing", 0, ""
    if t3_seat != seat:
        return "allow", resolved, "seat_mismatch", 0, ""
    if resolved != "builder":
        return "allow", resolved, "not_builder", 0, ""
    body = dict(payload, stop_hook_active=payload.get("stop_hook_active") is True)
    status, code, stderr = run_hook(os.path.join(HOOKS, "stop_running_jobs.py"), [], body)
    if status == "refuse":
        text = stderr.strip() or "turn end refused"
        return "refuse", resolved, "running_jobs", len(text.splitlines()), text
    if status == "fault":
        return "fault", resolved, code, 0, ""
    return "allow", resolved, "turn_end_stands", 0, ""


def write_log(record):
    try:
        import seat_guard
        seat_guard.write_log(record)
    except Exception:
        pass


def codex_main(seat, t3_seat, payload, started):
    """The Codex Stop. A refusal is exit 2 with the reason on stderr and nothing on stdout; anything else is exit 0 and silent. A crash or a
    hook fault allows the stop and is logged as stop_fault. The log gets a fixed code and counts only."""
    try:
        outcome, resolved, code, count, text = decide_codex(seat, t3_seat, payload)
    except Exception as error:  # a stop fails open
        outcome, resolved, code, count, text = "fault", None, "crash_%s" % type(error).__name__, 0, ""
    kind = "stop"
    if outcome == "fault":
        kind, outcome = "stop_fault", "allow"
    write_log({"id": str(__import__("uuid").uuid4()), "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "kind": kind, "seat": seat,
               "resolved_seat": resolved, "harness": "codex", "outcome": outcome, "reason": code, "count": count,
               "duration_ms": round((time.monotonic() - started) * 1000, 3)})
    if outcome == "refuse":
        sys.stderr.write(text + "\n")
        return 2
    return 0


def main(argv):
    started = time.monotonic()
    harness = None
    args = list(argv)
    if args[:1] == ["--harness"] and len(args) >= 2:
        harness, args = args[1], args[2:]
    if harness not in ("claude", "antigravity", "codex"):
        harness = "claude"
    seat = os.environ.get("COORDINATOR_SEAT") or ""
    payload = read_payload()
    if harness == "codex":
        return codex_main(seat, os.environ.get("T3_SEAT") or "", payload, started)
    outcome, resolved, reason = "allow", None, "fault: nothing decided"
    try:
        outcome, resolved, reason = decide(harness, seat, args, payload)
    except Exception as error:  # a stop fails open
        outcome, reason = "allow", "crash: %s" % type(error).__name__
    try:
        import seat_guard
        seat_guard.write_log({"id": str(__import__("uuid").uuid4()), "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "kind": "stop",
                              "seat": seat, "resolved_seat": resolved, "harness": harness, "outcome": outcome, "reason": reason[:512],
                              "duration_ms": round((time.monotonic() - started) * 1000, 3)})
    except Exception:
        pass
    if outcome != "refuse":
        if harness == "antigravity":
            print("{}")
        return 0
    if harness == "antigravity":
        print(json.dumps({"decision": "continue", "reason": reason}))
        return 0
    sys.stderr.write(reason + "\n")
    return 2


if __name__ == "__main__":
    try:
        code = main(sys.argv[1:])
    except BaseException:
        code = 0  # fail open
        if "--harness" in sys.argv and sys.argv[sys.argv.index("--harness") + 1:sys.argv.index("--harness") + 2] == ["antigravity"]:
            print("{}")
    sys.exit(code)
