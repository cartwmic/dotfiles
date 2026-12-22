#!/usr/bin/env python3
"""Cursor preToolUse hook for the browse-only guard: run the shared browse_only hook and answer in Cursor's format.

Cursor sends a preToolUse payload on stdin whose tool_name is Shell, Read, Write, Edit, MCP:<tool> or CallDynamicTool
(cursor.com/docs/hooks; the MCP shapes are the ones t3-hook's cursor.ts also maps). This adapter maps that payload to the
{tool_name, tool_input} form the shared hook reads, runs ~/.local/share/agent-harness/hooks/browse_only_hook.py --harness cursor,
and on its exit 2 (refusal, reason on stderr), or no answer in GUARD_LIMIT_S, prints {"permission": "deny", ...} and exits 0. Every other case prints nothing and
exits 1: a call that passes, another tool, garbage input, a missing shared hook and an error in this file. Cursor reads exit 1 as
"hook failed, action proceeds", so the call runs without an answer from this guard. The guard never answers "allow":
~/.cursor/hooks.json is user-level, so the guard also runs in a person's own Cursor sessions, and an allow could skip their
approval prompts. A fault here lets the call run, so it does not stop an agent.

Mapping: Shell becomes Bash (the core's shell rules read tool_input.command); Read, Write and Edit pass through under their own
names (the cookie rule reads Read's file_path, the tamper rule Write's and Edit's); a direct MCP call MCP:<rest> becomes
mcp__<rest>; a deferred MCP call CallDynamicTool with tool_input.namespace and tool_input.toolName becomes
mcp__<namespace>__<toolName> with tool_input.arguments as the input. Every other tool is not this guard's business.
"""
import json
import os
import runpy
import subprocess
import sys

GUARD_LIMIT_S = 25  # longer than the hook's own 15 s, for one that is slow to start


def deny(reason):
    return {"permission": "deny", "user_message": reason, "agent_message": reason}


def core_payload(data):
    """Cursor's payload mapped to {tool_name, tool_input} as the shared hook reads it, or None when this adapter does not decide it."""
    if not isinstance(data, dict):
        return None
    name = data.get("tool_name")
    tool_input = data.get("tool_input")
    if not isinstance(tool_input, dict):
        tool_input = {}
    if name == "Shell":
        return {"tool_name": "Bash", "tool_input": tool_input}
    if name in ("Read", "Write", "Edit"):
        return {"tool_name": name, "tool_input": tool_input}
    if isinstance(name, str) and name.startswith("MCP:"):
        return {"tool_name": "mcp__" + name[len("MCP:"):], "tool_input": tool_input}
    if name == "CallDynamicTool":
        namespace = tool_input.get("namespace")
        tool = tool_input.get("toolName")
        if isinstance(namespace, str) and isinstance(tool, str):
            return {"tool_name": "mcp__%s__%s" % (namespace, tool), "tool_input": tool_input.get("arguments") or {}}
    return None


def decide(raw):
    data = json.loads(raw)
    payload = core_payload(data)
    if payload is None:
        return None
    hook = os.path.join(os.environ.get("HOME") or os.path.expanduser("~"), ".local/share/agent-harness/hooks/browse_only_hook.py")
    if not os.path.isfile(hook):
        return None  # python exits 2 for a file it cannot open, which would read as a refusal
    cwd = data.get("cwd")
    try:
        result = subprocess.run([sys.executable, "-I", "-X", "pycache_prefix=/var/empty", hook, "--harness", "cursor"], input=json.dumps(payload),
                                capture_output=True, text=True, timeout=GUARD_LIMIT_S,
                                cwd=cwd if isinstance(cwd, str) and os.path.isdir(cwd) else None)
    except subprocess.TimeoutExpired:
        return deny(runpy.run_path(os.path.join(os.path.dirname(hook), "guard_deadline.py"))["expired"]("browse-only check", GUARD_LIMIT_S, "cursor"))
    return deny(result.stderr.strip()) if result.returncode == 2 else None


def main():
    try:
        answer = decide(sys.stdin.read())
    except Exception:
        return 1
    if answer is None:
        return 1  # no output, exit 1: Cursor reads this as "hook failed, action proceeds"; the guard never answers allow
    print(json.dumps(answer))
    return 0


if __name__ == "__main__":
    sys.exit(main())
