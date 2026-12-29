#!/usr/bin/env python3
"""Antigravity (agy) PreToolUse hook for run_command, grep_search and find_by_name: run the shared guard classifier and answer in agy's format.

agy sends one JSON object on stdin: {"hookEventName": "PreToolUse", "toolCall": {"name": "...", "args": {...}},
"cwd": "...", "conversationId": "...", "lastUserInput": "...", ...}. Only toolCall.args is judged (CommandLine for run_command, SearchPath for
grep_search, SearchDirectory and Pattern for find_by_name). lastUserInput is the user's prompt and is never read (a guard that matched it once
refused a prompt that merely named a refused command).
The classifier is ./refuse_pattern_kill.py beside this file (the one Claude Code, Codex, Cursor and Pi run; it also runs bash_rules.py). It reads a
Claude-shaped payload, so one is built here from toolCall.args, cwd and conversationId alone; the agy payload is not forwarded. Exit 2 is a refusal.
Answer, always one JSON object on stdout and exit 0:
  refused               {"decision": "deny", "reason": <the classifier's text>}
  passing search tool   {} (no opinion, so Antigravity keeps its own permission policy for grep_search and find_by_name)
  anything else         {"decision": "allow"}: a passing run_command, another tool, garbage input, a missing classifier, an error here.
A classifier still running after GUARD_LIMIT_S is a refusal too. Any other fault fails open, like the Claude, Codex and Cursor hooks: the command runs. Unlike Cursor's guard it answers "allow" (not nothing)
for a passing run_command, because agy's docs name no "no opinion" answer for skipping shell prompts; "allow" skips agy's own approval prompt for that command. Michael's call (the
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
    if not isinstance(call, dict):
        return {"decision": ALLOW}
    name = call.get("name")
    args = call.get("args")
    pass_reply = {} if name in ("grep_search", "find_by_name") else {"decision": ALLOW}
    if name == "run_command":
        command = args.get("CommandLine") if isinstance(args, dict) else None
        if not isinstance(command, str) or not command.strip():
            return pass_reply
        payload = {"tool_name": "run_command", "tool_input": {"command": command}}
    elif name == "grep_search":
        if not isinstance(args, dict):
            return pass_reply
        tool_input = {"path": args["SearchPath"]} if "SearchPath" in args else {}
        payload = {"tool_name": "Grep", "tool_input": tool_input}
    elif name == "find_by_name":
        if not isinstance(args, dict):
            return pass_reply
        tool_input = {}
        if "SearchDirectory" in args:
            tool_input["path"] = args["SearchDirectory"]
        if "Pattern" in args:
            tool_input["pattern"] = args["Pattern"]
        payload = {"tool_name": "Glob", "tool_input": tool_input}
    else:
        return pass_reply
    here = os.path.dirname(os.path.abspath(__file__))
    script = os.path.join(here, "refuse_pattern_kill.py")
    if not os.path.isfile(script):
        return pass_reply  # python exits 2 for a file it cannot open, which would read as a refusal
    raw_cwd = data.get("cwd") if isinstance(data.get("cwd"), str) and data.get("cwd") else None
    run_cwd = raw_cwd if raw_cwd and os.path.isdir(raw_cwd) else None
    if raw_cwd:
        payload["cwd"] = raw_cwd
    if isinstance(data.get("conversationId"), str):
        payload["session_id"] = data["conversationId"]
    try:
        py_flags = ["-I", "-B"] if sys.dont_write_bytecode else ["-I"]
        result = subprocess.run([sys.executable, *py_flags, script], input=json.dumps(payload), capture_output=True, text=True, timeout=GUARD_LIMIT_S, cwd=run_cwd)
    except subprocess.TimeoutExpired:
        return {"decision": "deny", "reason": runpy.run_path(os.path.join(here, "guard_deadline.py"))["expired"]("shell command check", GUARD_LIMIT_S, "antigravity")}
    if result.returncode == 2:
        return {"decision": "deny", "reason": result.stderr.strip()}
    return pass_reply


def main():
    try:
        answer = decide(sys.stdin.read())
    except Exception:
        answer = {"decision": ALLOW}
    print(json.dumps(answer))
    return 0


if __name__ == "__main__":
    sys.exit(main())
