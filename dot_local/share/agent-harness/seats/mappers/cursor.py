"""Cursor preToolUse payload for seat_guard: read(payload) -> (raw name, mapped canonical name), answer(outcome, reason) -> (stdout, stderr, exit).

The mapping is the one dot_cursor/hooks/executable_browse_only_guard.py uses, plus Delete -> Write (a file delete is a file write for the policy):
Shell -> Bash; Read, Write, Edit unchanged; MCP:<rest> -> mcp__<rest>; CallDynamicTool with tool_input.namespace and tool_input.toolName -> mcp__<namespace>__<toolName>.
A name with missing fields keeps its raw name.
Only names are logged; tool_input (the arguments) never is.
Deny is {"permission":"deny",...} on stdout, exit 0. Allow prints nothing and exits 1 ("no opinion"): ~/.cursor/hooks.json is user-level, so the
guard never answers "allow" (an allow could skip a person's own approval prompt).
"""
import json


def read(payload):
    if not isinstance(payload, dict):
        raise ValueError("payload is not an object")
    name = payload.get("tool_name")
    if not isinstance(name, str) or not name:
        raise ValueError("payload has no tool_name")
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    if name == "Shell":
        return name, "Bash"
    if name in ("Read", "Write", "Edit"):
        return name, name
    if name == "Delete":
        return name, "Write"
    if name.startswith("MCP:"):
        return name, "mcp__" + name[len("MCP:"):]
    if name == "CallDynamicTool":
        namespace, tool = tool_input.get("namespace"), tool_input.get("toolName")
        if isinstance(namespace, str) and isinstance(tool, str):
            return name, "mcp__%s__%s" % (namespace, tool)
    return name, name


def answer(outcome, reason):
    if outcome == "deny":
        return json.dumps({"permission": "deny", "user_message": reason, "agent_message": reason}) + "\n", "", 0
    return "", "", 1
