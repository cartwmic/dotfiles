"""Pi tool_call payload for seat_guard: read(payload) -> (raw name, mapped Claude name), answer(outcome, reason) -> (stdout, stderr, exit).

The Pi extension (dot_pi/private_agent/extensions/seat-guard) sends Pi's own tool name. Pi's built-in tools map to the names the policy's
tool classes use: bash and powershell to Bash (both run a shell command), read to Read, write to Write, edit to Edit, and the read-only
grep, find and ls to Grep, Glob and LS (the read class). An MCP name (mcp__<server>__<tool>) passes through unchanged. Any other name passes
through unchanged too, so a restricted seat denies it.
Deny is exit 2 with the reason on stderr, as Claude's mapper answers; allow is exit 0 with no output.
"""

PI_TO_CLAUDE = {
    "bash": "Bash",
    "powershell": "Bash",
    "read": "Read",
    "write": "Write",
    "edit": "Edit",
    "grep": "Grep",
    "find": "Glob",
    "ls": "LS",
}


def read(payload):
    name = payload.get("tool_name") if isinstance(payload, dict) else None
    if not isinstance(name, str) or not name:
        raise ValueError("payload has no tool_name")
    return name, PI_TO_CLAUDE.get(name, name)


def answer(outcome, reason):
    if outcome == "deny":
        return "", "seat guard: " + reason + "\n", 2
    return "", "", 0
