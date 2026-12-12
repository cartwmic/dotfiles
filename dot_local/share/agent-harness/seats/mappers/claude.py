"""Claude Code PreToolUse payload for seat_guard: read(payload) -> (raw name, mapped name), answer(outcome, reason) -> (stdout, stderr, exit).

Claude names are the canonical names, so mapped == raw. An unknown name passes through unchanged (a restricted seat then denies it).
Deny is exit 2 with the reason on stderr; allow is exit 0 with no output (Claude reads only exit 2 as a block).
"""


def read(payload):
    name = payload.get("tool_name") if isinstance(payload, dict) else None
    if not isinstance(name, str) or not name:
        raise ValueError("payload has no tool_name")
    return name, name


def answer(outcome, reason):
    if outcome == "deny":
        return "", "seat guard: " + reason + "\n", 2
    return "", "", 0
