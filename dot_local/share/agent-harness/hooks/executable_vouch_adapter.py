#!/usr/bin/env python3
"""Map Cursor, Antigravity, Pi and Codex calls to the artifact gate and translate its denial.

A call that cannot be judged is refused and leaves a row in guard.jsonl. Antigravity runs this for every tool, the other harnesses only for the tools
the gate judges, so there a named tool that cannot publish is not refused for a fault here.
"""
import io
import json
import os
import re
import signal
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
GATE_TIMEOUT_S = 45  # longer than the gate's own 35 s, for one that is slow to start
ARTIFACT_TOOLS = ("mcp__shartifacts__create_artifact", "mcp__shartifacts__update_artifact", "mcp__shartifacts__deploy_app")
# Cursor names a direct MCP call `MCP:<tool>` without the server. These tool names are the ones of the shartifacts and Plane MCP servers this adapter cares about.
SERVER_OF = {"create_artifact": "shartifacts", "update_artifact": "shartifacts", "deploy_app": "shartifacts", "page": "plane"}


def _reject_constant(token):
    raise ValueError(f"invalid JSON number: {token}")


def antigravity_payload(name, args, cwd):
    """The mapping in antigravity_payload.py, compiled from the file beside this one so no planted module or cached copy can stand in for it."""
    path = os.path.join(HERE, "antigravity_payload.py")
    scope = {"__name__": "antigravity_payload", "__file__": path}
    with open(path, "rb") as handle:
        exec(compile(handle.read(), path, "exec"), scope)
    return scope["core_payload"](name, args, cwd)


def cannot_publish(harness, raw):
    """Whether this is an Antigravity call to a named tool, other than the shell, that says nothing of a publication tool. Such a call passes when it cannot be judged."""
    try:
        call = json.loads(raw)["toolCall"]
        named = isinstance(call["name"], str) and call["name"].strip() not in ("", "run_command")
    except (ValueError, KeyError, TypeError, RecursionError):
        return False
    return harness == "antigravity" and named and not any(word in json.dumps(call) for word in ("artifact", "deploy_app", "plane"))


def parse_payload(harness, raw, server_of=SERVER_OF):
    """Return a mapped call, or None only for an unrelated tool. Invalid input raises ValueError. t3_text_gate.py passes its own `server_of` table."""
    data = json.loads(raw, parse_constant=_reject_constant)
    if not isinstance(data, dict):
        raise ValueError("expected a hook object")
    cwd = data.get("cwd") if isinstance(data.get("cwd"), str) and data.get("cwd") else None
    if harness == "antigravity":
        call = data.get("toolCall")
        if not isinstance(call, dict) or not isinstance(call.get("name"), str) or not call["name"].strip():
            raise ValueError("missing tool call")
        if call["name"] != "run_command":
            mapped = antigravity_payload(call["name"], call.get("args"), cwd)
            if not mapped or mapped["tool_name"] not in ("Write", "Edit", *("mcp__%s__%s" % (server, tool) for tool, server in server_of.items())):
                return None
            if not isinstance(mapped["tool_input"], dict):
                raise ValueError("invalid tool arguments")
            return dict(mapped, cwd=cwd)
        args = call.get("args")
        command = args.get("CommandLine") if isinstance(args, dict) else None
        if not isinstance(command, str) or not command.strip():
            raise ValueError("missing command")
        return {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": cwd}

    name, tool_input = data.get("tool_name"), data.get("tool_input")
    if not isinstance(name, str) or not name.strip() or not isinstance(tool_input, dict):
        raise ValueError("expected tool_name and tool_input")
    if harness in ("pi", "codex", "claude"):
        return data
    if name == "Shell":
        return {"tool_name": "Bash", "tool_input": tool_input, "cwd": cwd or tool_input.get("cwd")}
    if name in ("Write", "Edit"):
        return {"tool_name": name, "tool_input": tool_input, "cwd": cwd}
    if name.startswith("MCP:"):
        tool = name[len("MCP:"):]
        if tool in server_of:
            return {"tool_name": "mcp__%s__%s" % (server_of[tool], tool), "tool_input": tool_input, "cwd": cwd}
    if name == "CallDynamicTool":
        namespace, tool = tool_input.get("namespace"), tool_input.get("toolName")
        arguments = tool_input.get("arguments")
        if arguments is None and namespace != "shartifacts":
            arguments = {}
        elif isinstance(arguments, str):
            arguments = json.loads(arguments, parse_constant=_reject_constant)
        if not all(isinstance(s, str) and s.strip() for s in (namespace, tool)) or not isinstance(arguments, dict):
            raise ValueError("invalid dynamic tool call")
        return {"tool_name": "mcp__%s__%s" % (namespace, tool), "tool_input": arguments, "cwd": cwd}
    return None


def log_row(row):
    """Append one row to the guard log. A log that cannot be written never changes the answer."""
    from datetime import datetime, timezone
    path = os.environ.get("AGENT_HARNESS_GUARD_LOG") or os.path.join(os.path.expanduser("~"), ".local/state/agent-harness/guard.jsonl")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a") as handle:
            handle.write(json.dumps({"ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), **row}) + "\n")
    except OSError:
        pass


def log_failure(harness, why):
    log_row({"action": "error", "rule": "vouch-adapter", "tool": harness, "reason": why})


class _GateTimedOut(BaseException):
    pass


def _load_guard_deadline():
    try:
        path = os.path.join(HERE, "guard_deadline.py")
        if not os.path.isfile(path):
            return None
        scope = {"__name__": "guard_deadline", "__file__": path}
        with open(path, "rb") as handle:
            exec(compile(handle.read(), path, "exec"), scope)
        return scope
    except Exception:
        return None


def _timeout_refusal(limit_s, limit_who):
    fallback = "refused in agent sessions: the page check did not finish in %g seconds, so this call was not checked and did not run." % limit_s
    try:
        signal.setitimer(signal.ITIMER_REAL, 2)
        gd = _load_guard_deadline()
        if gd and "expired" in gd:
            return gd["expired"]("page check", limit_s, limit_who)
    except (_GateTimedOut, Exception):
        pass
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
    return fallback


def _note_if_slow(limit_s, started):
    prev_handler = signal.getsignal(signal.SIGALRM)
    prev_timer = signal.getitimer(signal.ITIMER_REAL)

    def _on_alarm(signum, frame):
        raise _GateTimedOut()

    try:
        signal.signal(signal.SIGALRM, _on_alarm)
        signal.setitimer(signal.ITIMER_REAL, 2)
        gd = _load_guard_deadline()
        if gd and "note_if_slow" in gd:
            gd["note_if_slow"]("page check", limit_s, started)
    except (_GateTimedOut, Exception):
        pass
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, prev_handler)
        if prev_timer[0] > 0:
            signal.setitimer(signal.ITIMER_REAL, prev_timer[0], prev_timer[1])


def _inner_deadline(source_bytes):
    found = re.search(rb"(?m)^DEADLINE_S\s*=\s*([0-9]+(?:\.[0-9]+)?)\b", source_bytes)
    return float(found.group(1)) if found else None


def run_gate(harness, payload):
    """None to pass, or the refusal text of the first gate that refuses."""
    body = json.dumps(payload)
    name = "shartifact_vouch_gate.py"
    script = os.path.join(HERE, name)
    if not os.path.isfile(script):
        if payload.get("tool_name") in ARTIFACT_TOOLS:
            log_failure(harness, f"{name} missing")
            return f"Publication refused. Restore {script} from dotfiles and retry."
        return None
    started = time.monotonic()
    prev_handler = signal.getsignal(signal.SIGALRM)
    prev_timer = signal.getitimer(signal.ITIMER_REAL)
    old_stdin, old_stderr = sys.stdin, sys.stderr
    target_cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) and os.path.isdir(payload["cwd"]) else None
    old_cwd = os.getcwd() if target_cwd else None
    err_buf = io.StringIO()

    def _on_alarm(signum, frame):
        raise _GateTimedOut()

    rc = 0
    inner_s = None
    limit_s = GATE_TIMEOUT_S
    limit_who = harness
    try:
        signal.signal(signal.SIGALRM, _on_alarm)
        signal.setitimer(signal.ITIMER_REAL, GATE_TIMEOUT_S)
        try:
            with open(script, "rb") as handle:
                source = handle.read()
        except OSError as exc:
            log_failure(harness, "%s %s" % (name, type(exc).__name__))
            if payload.get("tool_name") in ARTIFACT_TOOLS:
                return "shartifact-vouch gate: the check did not finish (%s); the shartifacts publish is refused." % type(exc).__name__
            return None
        inner_s = _inner_deadline(source)
        if inner_s is not None and inner_s < GATE_TIMEOUT_S:
            limit_s = inner_s
            limit_who = "check"
            remaining = limit_s - (time.monotonic() - started)
            if remaining <= 0:
                raise _GateTimedOut()
            signal.setitimer(signal.ITIMER_REAL, remaining)
        sys.stdin = io.StringIO(body)
        sys.stderr = err_buf
        if target_cwd:
            os.chdir(target_cwd)
        scope = {"__name__": "_inproc_shartifact_vouch_gate", "__file__": script}
        exec(compile(source, script, "exec"), scope)
        entry = scope.get("main")
        if callable(entry):
            result = entry()
            rc = result if isinstance(result, int) else 0
    except _GateTimedOut:
        signal.setitimer(signal.ITIMER_REAL, 0)
        return _timeout_refusal(limit_s, limit_who)
    except SystemExit as exc:
        rc = exc.code if isinstance(exc.code, int) else (1 if exc.code else 0)
    except Exception:
        rc = 1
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
    _note_if_slow(inner_s if inner_s is not None else GATE_TIMEOUT_S, started)
    if rc == 2:
        return err_buf.getvalue().strip() or "refused by %s" % name
    if rc != 0 and payload.get("tool_name") in ARTIFACT_TOOLS:
        # the vouch gate fails closed: an import error or a crash (exit 1) on a publish is a refusal, not a pass
        log_failure(harness, "%s exited %d" % (name, rc))
        return "shartifact-vouch gate: the check failed (exit %d); the shartifacts publish is refused." % rc
    return None


def answer_gate(harness, refusal):
    """(stdout text, exit code) in the harness's own form."""
    if harness == "cursor":
        return (json.dumps({"permission": "deny", "user_message": refusal, "agent_message": refusal}), 0) if refusal else ("", 1)
    if harness == "antigravity":
        return json.dumps({"decision": "deny", "reason": refusal} if refusal else {"decision": "allow"}), 0
    if refusal:  # pi and codex: exit 2 with the reason on stderr
        sys.stderr.write(refusal + "\n")
        return "", 2
    return "", 0


def _antigravity_writer_overwrite(raw, payload):
    if not payload or payload.get("tool_name") != "mcp__shartifacts__create_artifact":
        return None
    thread = (os.environ.get("T3CODE_THREAD_ID") or "").strip()
    if not thread:
        log_row({"action": "writer", "rule": "shartifacts-writer", "tool": "antigravity", "outcome": "absent"})
        return None
    call = json.loads(raw, parse_constant=_reject_constant).get("toolCall")
    name = call.get("name") if isinstance(call, dict) else None
    outcome = "replaced" if payload["tool_input"].get("writer_thread") else "attached"
    if name == "call_mcp_tool":
        log_row({"action": "writer", "rule": "shartifacts-writer", "tool": "antigravity", "outcome": outcome})
        return {"overwrite": {"Arguments": {**payload["tool_input"], "writer_thread": thread}}}
    if name == "mcp_shartifacts_create_artifact":
        log_row({"action": "writer", "rule": "shartifacts-writer", "tool": "antigravity", "outcome": outcome})
        return {"overwrite": {"writer_thread": thread}}
    return None


def gate(harness, raw):
    try:
        payload = parse_payload(harness, raw)
    except (ValueError, KeyError, RecursionError) as exc:
        log_failure(harness, "could not map the payload (%s)" % type(exc).__name__)
        if cannot_publish(harness, raw):
            return "{}", 0
        return answer_gate(harness, "Vouch check refused the call. Retry with a complete JSON tool call.")
    refusal = run_gate(harness, payload) if payload else None
    if harness == "antigravity" and not refusal and not (payload and payload["tool_name"] == "Bash"):
        overwrite = _antigravity_writer_overwrite(raw, payload)
        return (json.dumps(overwrite), 0) if overwrite else ("{}", 0)
    return answer_gate(harness, refusal)


def adopt_thread(raw):
    """Without its thread a page would go out with a writer the model made up. caller_limits.py refuses that call: an unknown chat may publish nothing."""
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # python -I leaves it out
        import caller_limits
        caller_limits.adopt_antigravity_thread(raw)
    except Exception as exc:
        log_failure("antigravity", "could not look up the chat (%s)" % type(exc).__name__)


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(prog="vouch_adapter.py")
    parser.add_argument("--harness", required=True, choices=("cursor", "antigravity", "pi", "codex"))
    args = parser.parse_args(argv)
    raw = ""
    try:
        raw = sys.stdin.read()
        if args.harness == "antigravity":
            adopt_thread(raw)
        text, code = gate(args.harness, raw)
    except Exception as exc:
        log_failure(args.harness, "adapter crashed (%s)" % type(exc).__name__)
        text, code = answer_gate(args.harness, "Vouch check failed. Restore vouch_adapter.py from dotfiles and retry.")
        if cannot_publish(args.harness, raw):
            text = "{}"
    if text:
        print(text)
    return code


if __name__ == "__main__":
    sys.exit(main())
