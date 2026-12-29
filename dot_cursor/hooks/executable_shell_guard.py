#!/usr/bin/env python3
"""Cursor preToolUse hook for the Shell and Grep tools: run the shared guard classifier and answer in Cursor's format.

Cursor sends {"tool_name": "Shell", "tool_input": {"command", "cwd", "timeout"}, ...} or
{"tool_name": "Grep", "tool_input": {"pattern", "file_path", "glob", "output_mode"}, "cwd": "...", ...} on stdin. The classifier is
~/.local/share/agent-harness/hooks/refuse_pattern_kill.py (the one Claude Code, Codex and Pi run): it reads the Claude-shaped JSON,
exits 2 with the reason on stderr to refuse. For Grep, file_path is mapped to path so the shared home-directory search rule judges it.
Here exit 2, or no answer in GUARD_LIMIT_S, prints {"permission": "deny", ...} and exits 0. Every other case
prints nothing and exits 1: a command or search that passes, another tool, garbage input, a missing classifier and an error in this file.
Cursor reads exit 1 as "hook failed, action proceeds", so the call runs without an answer from this guard.
The guard never answers "allow". ~/.cursor/hooks.json is user-level, so the guard also runs in a person's own Cursor
sessions, and an allow could skip their approval prompts. A fault in this file lets the call run, so it does not stop an agent.
Cursor's Shell cwd is inside tool_input (and Grep's is top-level), and the classifier reads a top-level one, so it runs in that directory.
"""
import json
import os
import runpy
import subprocess
import sys

GUARD_LIMIT_S = 25  # longer than the classifier's own 15 s, for one that is slow to start


def deny(reason):
    return {"permission": "deny", "user_message": reason, "agent_message": reason}


def decide(raw):
    data = json.loads(raw)
    if not isinstance(data, dict):
        return None
    tool = data.get("tool_name")
    if tool not in ("Shell", "Grep"):
        return None
    tool_input = data.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    cwd = tool_input.get("cwd") if isinstance(tool_input.get("cwd"), str) else data.get("cwd")
    if not isinstance(cwd, str) or not cwd:
        cwd = None
    payload_text = raw
    if tool == "Grep":
        mapped = dict(tool_input)
        if "path" not in mapped and "file_path" in mapped:
            mapped["path"] = mapped["file_path"]
        forwarded = dict(data, tool_input=mapped)
        if cwd:
            forwarded["cwd"] = cwd
        payload_text = json.dumps(forwarded)
    script = os.path.join(os.environ.get("HOME") or os.path.expanduser("~"), ".local/share/agent-harness/hooks/refuse_pattern_kill.py")
    if not os.path.isfile(script):
        return None  # python exits 2 for a file it cannot open, which would read as a refusal
    try:
        result = subprocess.run([sys.executable, "-I", script], input=payload_text, capture_output=True, text=True, timeout=GUARD_LIMIT_S,
                                cwd=cwd if isinstance(cwd, str) and os.path.isdir(cwd) else None)
    except subprocess.TimeoutExpired:
        return deny(runpy.run_path(os.path.join(os.path.dirname(script), "guard_deadline.py"))["expired"]("shell command check", GUARD_LIMIT_S, "cursor"))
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
