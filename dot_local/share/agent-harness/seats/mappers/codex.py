"""Codex PreToolUse payload for seat_guard: read(payload) -> (raw name, mapped name), answer(outcome, reason) ->
(stdout, stderr, exit).

One mapping turns Codex's tool names into the Claude shape that seat_policy.tool_class reads
(amended.md lines 115-118):
- apply_patch is Edit (file_write).
- The two T3 names, mcp__t3_code_direct__<tool> and mcp__t3-code__<tool>, are the canonical mcp__t3-code__<tool> (t3_orchestration).
- A shell call is Bash. Every other name is passed through unchanged, so a name no class lists stays unclassified and the caller decides.
A payload with no tool name is refused, so the caller fails closed.

A deny is Codex's own PreToolUse JSON on stdout with exit 0 (the shape the probe tested: hookSpecificOutput, permissionDecision deny). An
allow prints nothing and exits 0.

patch_paths(text) is the one reader of an apply_patch text: every Add, Update and Delete target and every Move to destination, in order.
The guard and the hook adapter name a patch's paths through it, so they agree on what a patch writes.
"""
import json
import os
import re
import types
from pathlib import Path

TOOL_ALIASES = {"apply_patch": "Edit",
                # Both observed listing names belong to the class that lead and builder deny.
                "collaboration::list_agents": "ListAgents", "collaborationlist_agents": "ListAgents",
                # Codex can join the collaboration namespace and operation without a separator.
                # Match only the two helper operations. Bare names stay unclassified.
                "collaborationspawn_agent": "Agent", "collaborationwait_agent": "Agent",
                "collaboration::spawn_agent": "Agent", "collaboration::wait_agent": "Agent",
                "collaboration::send_input": "SendMessage", "collaboration::resume_agent": "SendMessage",
                "collaboration::close_agent": "TaskStop"}
T3_ALIASES = ("mcp__t3_code_direct__", "mcp__t3-code__")
T3_CANONICAL = "mcp__t3-code__"
PATCH_FILE = re.compile(r"^\*\*\* (?:Add File|Update File|Delete File): (.+?)\s*$")
PATCH_MOVE = re.compile(r"^\*\*\* Move to: (.+?)\s*$")
PATCH_MARKERS = ("*** Begin Patch", "*** End Patch", "*** End of File")


def mapped_name(raw):
    """The Claude-shape name for one raw Codex tool name. The guard and adapter share this mapping."""
    if raw in TOOL_ALIASES:
        return TOOL_ALIASES[raw]
    for prefix in T3_ALIASES:
        if raw.startswith(prefix):
            return T3_CANONICAL + raw[len(prefix):]
    return raw


def read(payload):
    name = payload.get("tool_name") if isinstance(payload, dict) else None
    if not isinstance(name, str) or not name:
        raise ValueError("payload has no tool_name")
    return name, mapped_name(name)


def patch_paths(text):
    """Every path an apply_patch text writes, in order: each Add, Update or Delete target and each Move to destination. Raises ValueError
    (the caller refuses) when the text is not a patch this reads: not a string, a line starting with *** that is none of the known forms
    (a directive is never skipped), an empty path, or no file at all. A line without *** is body text and names nothing."""
    if not isinstance(text, str):
        raise ValueError("the patch text is not a string")
    paths = []
    for line in text.splitlines():
        if not line.startswith("***"):
            continue
        line = line.rstrip()
        if line in PATCH_MARKERS:
            continue
        match = PATCH_FILE.match(line) or PATCH_MOVE.match(line)
        if match is None:
            raise ValueError("an unknown patch line")
        paths.append(match.group(1))
    if not paths:
        raise ValueError("the patch names no file")
    return tuple(paths)


def browse_rule(payload, mapped):
    """Bash has its own wrapper. For other tools check every target against the shared policy."""
    if mapped == "Bash":
        return None
    try:
        path = Path(__file__).resolve().parents[2] / "hooks/browse_only.py"
        core = types.ModuleType("browse_only")
        exec(compile(path.read_bytes(), str(path), "exec"), core.__dict__)
        args = payload.get("tool_input") or {}
        home = str(Path.home())
        cwd = payload.get("cwd") or os.getcwd()
        if payload["tool_name"] == "apply_patch":
            paths = patch_paths(args.get("command"))
        else:
            paths = [args[k] for k in ("file_path", "path", "notebook_path") if args.get(k)]
        calls = [{"file_path": os.path.join(cwd, os.path.expanduser(os.path.expandvars(p)))} for p in paths]
        if any(core.decide(mapped, body, None, home) for body in [args, *calls]):
            return "codex_browse_only"
    except Exception:
        return "codex_browse_unavailable"
    return None


def answer(outcome, reason):
    if outcome == "deny":
        body = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}}
        return json.dumps(body) + "\n", "", 0
    return "", "", 0
