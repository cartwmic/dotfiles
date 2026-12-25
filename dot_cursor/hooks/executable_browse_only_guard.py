#!/usr/bin/env python3
"""Cursor preToolUse hook for the browse-only guard: run the shared browse_only hook and answer in Cursor's format.

Cursor sends a preToolUse payload on stdin whose tool_name is Shell, Read, MCP:<tool> or CallDynamicTool
(cursor.com/docs/hooks; the MCP shapes are the ones t3-hook's cursor.ts also maps). This adapter maps that payload to the
{tool_name, tool_input} form the shared hook reads, runs ~/.local/share/agent-harness/hooks/browse_only_hook.py --harness cursor,
and on its exit 2 (refusal, reason on stderr), or no answer in GUARD_LIMIT_S, prints {"permission": "deny", ...} and exits 0. Every other case prints nothing and
exits 1: a call that passes, another tool, garbage input, a missing shared hook and an error in this file. Cursor reads exit 1 as
"hook failed, action proceeds", so the call runs without an answer from this guard. The guard never answers "allow":
~/.cursor/hooks.json is user-level, so the guard also runs in a person's own Cursor sessions, and an allow could skip their
approval prompts. A fault here lets the call run, so it does not stop an agent.

Mapping: Shell becomes Bash (the core's shell rules read tool_input.command); Read passes through under its own
name (the cookie rule reads its file_path); a direct MCP call MCP:<rest> becomes
mcp__<rest>; a deferred MCP call CallDynamicTool with tool_input.namespace and tool_input.toolName becomes
mcp__<namespace>__<toolName> with tool_input.arguments as the input. Every other tool is not this guard's business.
"""
import io
import json
import os
import re
import signal
import sys
import time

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
    if name == "Read":
        return {"tool_name": name, "tool_input": tool_input}
    if isinstance(name, str) and name.startswith("MCP:"):
        return {"tool_name": "mcp__" + name[len("MCP:"):], "tool_input": tool_input}
    if name == "CallDynamicTool":
        namespace = tool_input.get("namespace")
        tool = tool_input.get("toolName")
        if isinstance(namespace, str) and isinstance(tool, str):
            return {"tool_name": "mcp__%s__%s" % (namespace, tool), "tool_input": tool_input.get("arguments") or {}}
    return None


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
            return deny(gd["expired"]("browse-only check", limit_s, limit_who))
    except (_GuardTimedOut, Exception):
        pass
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
    return deny(fallback)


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


def decide(raw):
    data = json.loads(raw)
    payload = core_payload(data)
    if payload is None:
        return None
    hook = os.path.join(os.environ.get("HOME") or os.path.expanduser("~"), ".local/share/agent-harness/hooks/browse_only_hook.py")
    if not os.path.isfile(hook):
        return None  # python exits 2 for a file it cannot open, which would read as a refusal
    here = os.path.dirname(hook)
    started = time.monotonic()
    prev_handler = signal.getsignal(signal.SIGALRM)
    prev_timer = signal.getitimer(signal.ITIMER_REAL)
    old_stdin, old_stderr = sys.stdin, sys.stderr
    cwd = data.get("cwd")
    target_cwd = cwd if isinstance(cwd, str) and os.path.isdir(cwd) else None
    old_cwd = os.getcwd() if target_cwd else None
    err_buf = io.StringIO()

    def _on_alarm(signum, frame):
        raise _GuardTimedOut()

    rc = 0
    inner_s = None
    limit_s = GUARD_LIMIT_S
    limit_who = "cursor"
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
        sys.stdin = io.StringIO(json.dumps(payload))
        sys.stderr = err_buf
        if target_cwd:
            os.chdir(target_cwd)
        scope = {"__name__": "_inproc_browse_only_hook", "__file__": hook}
        exec(compile(source, hook, "exec"), scope)
        entry = scope.get("main")
        if callable(entry):
            result = entry(["--harness", "cursor"])
            rc = result if isinstance(result, int) else 0
    except _GuardTimedOut:
        signal.setitimer(signal.ITIMER_REAL, 0)
        return _timeout_refusal(here, limit_s, limit_who)
    except SystemExit as exc:
        rc = exc.code if isinstance(exc.code, int) else (1 if exc.code else 0)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, prev_handler)
        if prev_timer[0] > 0:
            signal.setitimer(signal.ITIMER_REAL, prev_timer[0], prev_timer[1])
        sys.stdin, sys.stderr = old_stdin, old_stderr
        if old_cwd:
            try:
                os.chdir(old_cwd)
            except OSError:
                pass
    _note_if_slow(here, inner_s if inner_s is not None else GUARD_LIMIT_S, started)
    return deny(err_buf.getvalue().strip()) if rc == 2 else None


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
