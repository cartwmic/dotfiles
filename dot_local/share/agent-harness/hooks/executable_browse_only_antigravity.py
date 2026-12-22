#!/usr/bin/env python3
"""Antigravity (agy) PreToolUse hook for every tool: run the shared browse-only guard and answer in agy's format.

agy sends one JSON object on stdin: {"hookEventName": "PreToolUse", "toolCall": {"name": "run_command", "args": {"CommandLine": "..."}},
"cwd": "...", "conversationId": "...", "lastUserInput": "...", ...}. Only toolCall is judged; lastUserInput is the user's prompt and is
never read. core_payload maps the call to the Claude shape the shared hook CLI reads, and ./browse_only_hook.py --harness antigravity
beside this file, which holds the one rule table every harness shares, judges it and writes the refusal log. Exit 2 is a refusal.
Answer, always one JSON object on stdout and exit 0:
  refused                       {"decision": "deny", "reason": <the guard's message>}
  a run_command that passes     {"decision": "allow"}
  anything else that passes     {}: no decision, so agy's own approval rules still apply to a write, a read or an MCP call.
It fails open, like antigravity_guard.py beside it: garbage input, a missing hook, a timeout or an error here lets the call run.

The mapping covers the tools seen in real sessions (agy 1.6.1): run_command, write_file, edit_file, read_file, call_mcp_tool, and
mcp_<server>_<tool>, the form of a server that T3 hands to the session. The program also has browser tools of its own; they are not mapped.
vouch_adapter.py uses the same mapping. Personal profile only (docs/profiles.md): .chezmoiignore withholds this file and the .gemini wiring
from every other profile.
"""
import json
import os
import subprocess
import sys

HOOK = "browse_only_hook.py"
FILE_TOOLS = {"write_file": "Write", "edit_file": "Edit", "read_file": "Read"}


def text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("missing text argument")
    return value


def core_payload(name, args, cwd=None):
    """The call as {tool_name, tool_input}, or None for a tool the shared rules do not know. A known tool with unusable arguments raises ValueError."""
    if name not in FILE_TOOLS and name not in ("run_command", "call_mcp_tool") and not name.startswith("mcp_"):
        return None
    if not isinstance(args, dict):
        raise ValueError("expected tool arguments")
    if name == "run_command":
        return {"tool_name": "Bash", "tool_input": {"command": text(args.get("CommandLine"))}}
    if name in FILE_TOOLS:
        path = text(args.get("Path"))
        if isinstance(cwd, str) and not path.startswith("~"):
            path = os.path.join(cwd, path)
        return {"tool_name": FILE_TOOLS[name], "tool_input": {"file_path": path}}
    if name == "call_mcp_tool":
        server, tool, arguments = args.get("ServerName"), args.get("ToolName"), args.get("Arguments")
    else:
        server, _, tool = name[len("mcp_"):].partition("_")
        arguments = args
    if server == "t3-code" and tool == "tool_call" and isinstance(arguments, dict):  # T3 wraps most of its tools in this one
        tool, arguments = arguments.get("name"), arguments.get("arguments")
    if isinstance(arguments, str):
        arguments = json.loads(arguments)
    return {"tool_name": "mcp__%s__%s" % (text(server), text(tool)), "tool_input": {} if arguments is None else arguments}


def refusal(call, cwd):
    """The shared guard's message when it refuses the call, else None."""
    payload = core_payload(call["name"], call.get("args"), cwd)
    hook = os.path.join(os.path.dirname(os.path.abspath(__file__)), HOOK)
    if payload is None or not os.path.isfile(hook):
        return None  # python exits 2 for a file it cannot open, which would read as a refusal
    result = subprocess.run([sys.executable, "-I", "-X", "pycache_prefix=/var/empty", hook, "--harness", "antigravity"], input=json.dumps(payload), capture_output=True, text=True, timeout=20)
    return result.stderr.strip() if result.returncode == 2 else None


def decide(raw):
    passed = {}
    try:
        data = json.loads(raw)
        call = data["toolCall"]
        if call["name"] == "run_command":
            passed = {"decision": "allow"}
        reason = refusal(call, data.get("cwd"))
    except Exception:
        return passed
    return passed if reason is None else {"decision": "deny", "reason": reason}


def main():
    print(json.dumps(decide(sys.stdin.read())))
    return 0


if __name__ == "__main__":
    sys.exit(main())
