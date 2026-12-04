#!/usr/bin/env python3
"""Antigravity (agy) PreToolUse hook for its run_command tool: run the shared browse-only guard and answer in agy's format.

agy sends one JSON object on stdin: {"hookEventName": "PreToolUse", "toolCall": {"name": "run_command", "args": {"CommandLine": "..."}},
"cwd": "...", "conversationId": "...", "lastUserInput": "...", ...}. Only toolCall.args.CommandLine is judged; lastUserInput is the user's
prompt and is never read. The payload is mapped to the Claude shape the shared hook CLI reads ({tool_name: "Bash", tool_input: {command}})
and run through ./browse_only_hook.py --harness antigravity beside this file, which holds the one rule table every harness shares and
writes the refusal log. Exit 2 is a refusal. Answer, always one JSON object on stdout and exit 0:
  refused               {"decision": "deny", "reason": <the guard's message>}
  anything else         {"decision": "allow"}: a passing command, another tool, garbage input, a missing browse-only hook, a timeout, an error here.
It fails open, like antigravity_guard.py beside it: a fault in this file lets the command run.
agy shows a PreToolUse hook only its run_command tool calls; its file-write tools and MCP calls never reach a hook, so the browse-only
tamper and MCP rules cannot fire in this harness. Personal profile only (docs/profiles.md): .chezmoiignore withholds this file and the
.gemini wiring from every other profile.
"""
import json
import os
import subprocess
import sys

HOOK = "browse_only_hook.py"


def decide(raw):
    data = json.loads(raw)
    call = data.get("toolCall") if isinstance(data, dict) else None
    if not isinstance(call, dict) or call.get("name") != "run_command":
        return {"decision": "allow"}
    args = call.get("args")
    command = args.get("CommandLine") if isinstance(args, dict) else None
    if not isinstance(command, str) or not command.strip():
        return {"decision": "allow"}
    here = os.path.dirname(os.path.abspath(__file__))
    hook = os.path.join(here, HOOK)
    if not os.path.isfile(hook):
        return {"decision": "allow"}  # a missing hook must not read as a refusal
    payload = {"tool_name": "Bash", "tool_input": {"command": command}}
    result = subprocess.run([sys.executable, "-I", "-X", "pycache_prefix=/var/empty", hook, "--harness", "antigravity"], input=json.dumps(payload), capture_output=True, text=True, timeout=20)
    if result.returncode == 2:
        return {"decision": "deny", "reason": result.stderr.strip()}
    return {"decision": "allow"}


def main():
    try:
        answer = decide(sys.stdin.read())
    except Exception:
        answer = {"decision": "allow"}
    print(json.dumps(answer))
    return 0


if __name__ == "__main__":
    sys.exit(main())
