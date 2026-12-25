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
Each such call leaves one row in guard.jsonl, and so does a tool name the mapping does not know. A row holds the error's type or the tool's name, never an argument.

The mapping covers the tools seen in real sessions (agy 1.6.1): run_command, write_file, edit_file, read_file, call_mcp_tool, and
mcp_<server>_<tool>, the form of a server that T3 hands to the session. The program also names browser tools of its own. No real session was seen
using one; BROWSER_TOOLS sends each to the rule for browser-driving MCP tools, as Pi's guard does. Any other tool is not judged. vouch_adapter.py uses the same mapping. Personal profile only (docs/profiles.md): .chezmoiignore withholds this file and the .gemini wiring
from every other profile.
"""
import io
import json
import os
import re
import signal
import sys
import time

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


def parsed(arguments):
    """MCP arguments, which agy may send as JSON text."""
    return json.loads(arguments) if isinstance(arguments, str) else arguments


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
    arguments = parsed(arguments)
    if server == "t3-code" and tool == "tool_call" and isinstance(arguments, dict):  # T3 wraps most of its tools in this one
        tool, arguments = arguments.get("name"), parsed(arguments.get("arguments"))
    return {"tool_name": "mcp__%s__%s" % (text(server), text(tool)), "tool_input": {} if arguments is None else arguments}


def log(action, reason):
    """One row in guard.jsonl, the file the other guards write to."""
    from datetime import datetime, timezone
    state = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    path = os.environ.get("AGENT_HARNESS_GUARD_LOG") or os.path.join(state, "agent-harness/guard.jsonl")
    row = {"ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "action": action, "rule": "browse-only-adapter", "tool": "antigravity", "reason": reason}
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a") as handle:
            handle.write(json.dumps(row) + "\n")
    except OSError:
        pass


class _GuardTimedOut(BaseException):
    pass


def _load_guard_deadline(here):
    try:
        path = os.path.join(here, "guard_deadline.py")
        if not os.path.isfile(path):
            return None
        scope = {"__name__": "guard_deadline", "__file__": path}
        with open(path, "rb") as handle:
            exec(compile(handle.read(), path, "exec"), scope)
        return scope
    except Exception:
        return None


def _timeout_refusal(here, limit_s, limit_who):
    fallback = "refused in agent sessions: the browse-only check did not finish in %g seconds, so this call was not checked and did not run." % limit_s
    try:
        signal.setitimer(signal.ITIMER_REAL, 2)
        gd = _load_guard_deadline(here)
        if gd and "expired" in gd:
            return gd["expired"]("browse-only check", limit_s, limit_who)
    except (_GuardTimedOut, Exception):
        pass
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
    return fallback


def _note_if_slow(here, limit_s, started):
    prev_handler = signal.getsignal(signal.SIGALRM)
    prev_timer = signal.getitimer(signal.ITIMER_REAL)

    def _on_alarm(signum, frame):
        raise _GuardTimedOut()

    try:
        signal.signal(signal.SIGALRM, _on_alarm)
        signal.setitimer(signal.ITIMER_REAL, 2)
        gd = _load_guard_deadline(here)
        if gd and "note_if_slow" in gd:
            gd["note_if_slow"]("browse-only check", limit_s, started)
    except (_GuardTimedOut, Exception):
        pass
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, prev_handler)
        if prev_timer[0] > 0:
            signal.setitimer(signal.ITIMER_REAL, prev_timer[0], prev_timer[1])


def _exec_hook(source, hook, payload_json):
    """Run browse_only_hook.py in-process and return (rc, stderr_text)."""
    old_stdin, old_stderr = sys.stdin, sys.stderr
    err_buf = io.StringIO()
    rc = 0
    try:
        sys.stdin = io.StringIO(payload_json)
        sys.stderr = err_buf
        scope = {"__name__": "_inproc_browse_only_hook", "__file__": hook}
        exec(compile(source, hook, "exec"), scope)
        entry = scope.get("main")
        if callable(entry):
            result = entry(["--harness", "antigravity"])
            rc = result if isinstance(result, int) else 0
    except SystemExit as exc:
        rc = exc.code if isinstance(exc.code, int) else (1 if exc.code else 0)
    finally:
        sys.stdin, sys.stderr = old_stdin, old_stderr
    return rc, err_buf.getvalue()


def refusal(call, cwd):
    """The shared guard's message when it refuses the call, else None. Raises when the guard cannot answer."""
    payload = core_payload(call["name"], call.get("args"), cwd)
    if payload is None:
        log("not-judged", "unknown tool name: " + call["name"][:80])
        return None
    if payload["tool_name"] in ("Write", "Edit"):
        return None  # mapped for vouch_adapter.py; no rule of this guard judges a file edit
    here = os.path.dirname(os.path.abspath(__file__))
    hook = os.path.join(here, HOOK)
    if not os.path.isfile(hook):
        raise FileNotFoundError(HOOK)  # python exits 2 for a file it cannot open, which would read as a refusal
    started = time.monotonic()
    prev_handler = signal.getsignal(signal.SIGALRM)
    prev_timer = signal.getitimer(signal.ITIMER_REAL)

    def _on_alarm(signum, frame):
        raise _GuardTimedOut()

    inner_s = None
    limit_s = GUARD_LIMIT_S
    limit_who = "antigravity"
    try:
        signal.signal(signal.SIGALRM, _on_alarm)
        signal.setitimer(signal.ITIMER_REAL, GUARD_LIMIT_S)
        with open(hook, "rb") as handle:
            source = handle.read()
        found_deadline = re.search(rb"(?m)^DEADLINE_S\s*=\s*([0-9]+(?:\.[0-9]+)?)\b", source)
        inner_s = float(found_deadline.group(1)) if found_deadline else None
        if inner_s is not None and inner_s < GUARD_LIMIT_S:
            limit_s = inner_s
            limit_who = "check"
            remaining = limit_s - (time.monotonic() - started)
            if remaining <= 0:
                raise _GuardTimedOut()
            signal.setitimer(signal.ITIMER_REAL, remaining)
        rc, stderr_text = _exec_hook(source, hook, json.dumps(payload))
    except _GuardTimedOut:
        signal.setitimer(signal.ITIMER_REAL, 0)
        return _timeout_refusal(here, limit_s, limit_who)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, prev_handler)
        if prev_timer[0] > 0:
            signal.setitimer(signal.ITIMER_REAL, prev_timer[0], prev_timer[1])
    _note_if_slow(here, inner_s if inner_s is not None else GUARD_LIMIT_S, started)
    if rc not in (0, 2):
        raise RuntimeError("browse_only_hook exited %d" % rc)
    return stderr_text.strip() if rc == 2 else None


def decide(raw):
    passed = {}
    try:
        data = json.loads(raw)
        call = data["toolCall"]
        if call["name"] == "run_command":
            passed = {"decision": "allow"}
        reason = refusal(call, data.get("cwd"))
    except Exception as exc:
        log("error", type(exc).__name__)
        return passed
    return passed if reason is None else {"decision": "deny", "reason": reason}


def main():
    print(json.dumps(decide(sys.stdin.read())))
    return 0


if __name__ == "__main__":
    sys.exit(main())
