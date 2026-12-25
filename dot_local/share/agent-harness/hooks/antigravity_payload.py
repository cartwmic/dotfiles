"""Translate Antigravity (agy) PreToolUse tool calls to the {tool_name, tool_input} shape shared hooks read.

Used by caller_limits.py and vouch_adapter.py. Personal profile only (docs/profiles.md): .chezmoiignore withholds
this file from every other profile.

The mapping covers the tools seen in real sessions: run_command, write_file, edit_file, read_file, call_mcp_tool, and
mcp_<server>_<tool> (including unwrapping T3's mcp_t3-code_tool_call wrapper). Any other tool returns None.
"""
import os

FILE_TOOLS = {"write_file": "Write", "edit_file": "Edit", "read_file": "Read"}


def _text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("missing text argument")
    return value


def _parsed(arguments):
    """MCP arguments, which agy may send as JSON text."""
    if isinstance(arguments, str):
        import json
        return json.loads(arguments)
    return arguments


def core_payload(name, args, cwd=None):
    """Return {tool_name, tool_input}, or None for a tool with no Claude-shaped mapping. Raises ValueError on unusable arguments."""
    if name not in FILE_TOOLS and name not in ("run_command", "call_mcp_tool") and not name.startswith("mcp_"):
        return None
    if not isinstance(args, dict):
        raise ValueError("expected tool arguments")
    if name == "run_command":
        return {"tool_name": "Bash", "tool_input": {"command": _text(args.get("CommandLine"))}}
    if name in FILE_TOOLS:
        path = _text(args.get("Path"))
        if isinstance(cwd, str) and not path.startswith("~"):
            path = os.path.join(cwd, path)
        return {"tool_name": FILE_TOOLS[name], "tool_input": {"file_path": path}}
    if name == "call_mcp_tool":
        server, tool, arguments = args.get("ServerName"), args.get("ToolName"), args.get("Arguments")
    else:
        server, _, tool = name[len("mcp_"):].partition("_")
        arguments = args
    arguments = _parsed(arguments)
    if server == "t3-code" and tool == "tool_call" and isinstance(arguments, dict):  # T3 wraps most of its tools in this one
        tool, arguments = arguments.get("name"), _parsed(arguments.get("arguments"))
    return {"tool_name": "mcp__%s__%s" % (_text(server), _text(tool)), "tool_input": {} if arguments is None else arguments}


def pass_answer(raw):
    """Antigravity's passing answer: {"decision": "allow"} for run_command, {} (no opinion) for other tools."""
    import json
    try:
        call = json.loads(raw).get("toolCall")
        if isinstance(call, dict) and call.get("name") == "run_command":
            return {"decision": "allow"}
    except (ValueError, AttributeError):
        pass
    return {}
