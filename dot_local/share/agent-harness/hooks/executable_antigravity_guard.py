#!/usr/bin/env python3
"""Antigravity (agy) PreToolUse hook for its run_command tool: run the shared guard classifier and answer in agy's format.

agy sends one JSON object on stdin: {"hookEventName": "PreToolUse", "toolCall": {"name": "run_command", "args": {"CommandLine": "..."}},
"cwd": "...", "conversationId": "...", "lastUserInput": "...", ...}. Only toolCall.args.CommandLine is judged. lastUserInput is the
user's prompt and is never read (a guard that matched it once refused a prompt that merely named a refused command).
The classifier is ./refuse_pattern_kill.py beside this file (the one Claude Code, Codex, Cursor and Pi run; it also runs bash_rules.py). It reads a
Claude-shaped payload, so one is built here from CommandLine, cwd and conversationId alone; the agy payload is not forwarded. Exit 2 is a refusal.
Answer, always one JSON object on stdout and exit 0:
  refused               {"decision": "deny", "reason": <the classifier's text>}
  a big test run        {"decision": "allow", "overwrite": {"CommandLine": <the same command, sent to the cluster>}, "reason": <what changed>}
  anything else         {"decision": "allow"}: a passing command, another tool, garbage input, a missing classifier, an error here.
A classifier still running after GUARD_LIMIT_S is a refusal too. Any other fault fails open, like the Claude, Codex and Cursor hooks: the command runs. Unlike Cursor's guard it answers "allow" (not nothing)
for a passing command, because agy's docs name no "no opinion" answer; "allow" skips agy's own approval prompt for that command. Michael's call (the
brief for this harness); to keep agy's prompt instead, change ALLOW below to "ask", which agy documents as "prompt the user, respecting Always Allow".
"""
import json
import os
import runpy
import subprocess
import sys

ALLOW = "allow"
GUARD_LIMIT_S = 25  # longer than the classifier's own 15 s, for one that is slow to start


def decide(raw):
    data = json.loads(raw)
    call = data.get("toolCall") if isinstance(data, dict) else None
    if not isinstance(call, dict) or call.get("name") != "run_command":
        return {"decision": ALLOW}
    args = call.get("args")
    command = args.get("CommandLine") if isinstance(args, dict) else None
    if not isinstance(command, str) or not command.strip():
        return {"decision": ALLOW}
    here = os.path.dirname(os.path.abspath(__file__))
    script = os.path.join(here, "refuse_pattern_kill.py")
    if not os.path.isfile(script):
        return {"decision": ALLOW}  # python exits 2 for a file it cannot open, which would read as a refusal
    cwd = data.get("cwd") if isinstance(data.get("cwd"), str) and os.path.isdir(data["cwd"]) else None
    payload = {"tool_name": "run_command", "tool_input": {"command": command}}
    if cwd:
        payload["cwd"] = cwd
    if isinstance(data.get("conversationId"), str):
        payload["session_id"] = data["conversationId"]
    try:
        result = subprocess.run([sys.executable, "-I", script], input=json.dumps(payload), capture_output=True, text=True, timeout=GUARD_LIMIT_S, cwd=cwd)
    except subprocess.TimeoutExpired:
        return {"decision": "deny", "reason": runpy.run_path(os.path.join(here, "guard_deadline.py"))["expired"]("shell command check", GUARD_LIMIT_S, "antigravity")}
    if result.returncode == 2:
        return {"decision": "deny", "reason": result.stderr.strip()}
    if result.stdout.strip():
        changed = json.loads(result.stdout)["hookSpecificOutput"]
        return {"decision": ALLOW, "reason": changed["additionalContext"], "overwrite": {"CommandLine": changed["updatedInput"]["command"]}}
    return {"decision": ALLOW}


def main():
    try:
        answer = decide(sys.stdin.read())
    except Exception:
        answer = {"decision": ALLOW}
    print(json.dumps(answer))
    return 0


if __name__ == "__main__":
    sys.exit(main())
