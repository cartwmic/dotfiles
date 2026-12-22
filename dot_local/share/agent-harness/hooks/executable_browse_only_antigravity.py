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
A hook still running after GUARD_LIMIT_S is a refusal. Like antigravity_guard.py beside it, it lets a call run that it cannot read: garbage input, a missing hook or an error here.

The mapping covers the tools seen in real sessions (agy 1.6.1): run_command, write_file, edit_file, read_file, call_mcp_tool, and
mcp_<server>_<tool>, the form of a server that T3 hands to the session. The program also names browser tools of its own. No real session was seen
using one; BROWSER_TOOLS sends each to the rule for browser-driving MCP tools, as Pi's guard does. Any other tool is not judged. vouch_adapter.py uses the same mapping. Personal profile only (docs/profiles.md): .chezmoiignore withholds this file and the .gemini wiring
from every other profile.
"""
import json
import os
import runpy
import subprocess
import sys

HOOK = "browse_only_hook.py"
GUARD_LIMIT_S = 25  # longer than the hook's own 15 s, for one that is slow to start
FILE_TOOLS = {"write_file": "Write", "edit_file": "Edit", "read_file": "Read"}
BROWSER_TOOLS = frozenset("""
    browser_subagent invoke_browser_subagent open_browser_url read_browser_page list_browser_pages execute_browser_javascript capture_browser_screenshot
    capture_browser_console_logs click_browser_pixel browser_click_element browser_drag_pixel_to_pixel browser_get_dom browser_get_network_request browser_input
    browser_list_network_requests browser_mouse_down browser_mouse_up browser_mouse_wheel browser_move_mouse browser_press_key browser_refresh_page
    browser_resize_window browser_scroll browser_scroll_down browser_scroll_up browser_select_option
""".split())


def text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("missing text argument")
    return value


def core_payload(name, args, cwd=None):
    """The call as {tool_name, tool_input}, or None for a tool the shared rules do not know. A known tool with unusable arguments raises ValueError."""
    if name in BROWSER_TOOLS:
        return {"tool_name": "mcp__agy-browser__" + name, "tool_input": {}}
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
    here = os.path.dirname(os.path.abspath(__file__))
    hook = os.path.join(here, HOOK)
    if payload is None or not os.path.isfile(hook):
        return None  # python exits 2 for a file it cannot open, which would read as a refusal
    try:
        result = subprocess.run([sys.executable, "-I", "-X", "pycache_prefix=/var/empty", hook, "--harness", "antigravity"], input=json.dumps(payload), capture_output=True, text=True, timeout=GUARD_LIMIT_S)
    except subprocess.TimeoutExpired:
        return runpy.run_path(os.path.join(here, "guard_deadline.py"))["expired"]("browse-only check", GUARD_LIMIT_S, "antigravity")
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
