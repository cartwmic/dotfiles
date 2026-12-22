#!/usr/bin/env python3
"""Map Cursor, Antigravity, Pi and Codex calls to the artifact gate and translate its denial."""
import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
GATE_TIMEOUT_S = 40
ARTIFACT_TOOLS = ("mcp__shartifacts__create_artifact", "mcp__shartifacts__update_artifact", "mcp__shartifacts__deploy_app")
# Cursor names a direct MCP call `MCP:<tool>` without the server. These tool names are the ones of the shartifacts and Plane MCP servers this adapter cares about.
SERVER_OF = {"create_artifact": "shartifacts", "update_artifact": "shartifacts", "deploy_app": "shartifacts", "page": "plane"}


def _reject_constant(token):
    raise ValueError(f"invalid JSON number: {token}")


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
            return None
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
    path = os.environ.get("AGENT_HARNESS_GUARD_LOG") or os.path.join(os.path.expanduser("~"), ".local/state/agent-harness/guard.jsonl")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a") as handle:
            handle.write(json.dumps({"ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), **row}) + "\n")
    except OSError:
        pass


def log_failure(harness, why):
    log_row({"action": "error", "rule": "vouch-adapter", "tool": harness, "reason": why})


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
    try:
        done = subprocess.run([sys.executable, "-I", "-X", "pycache_prefix=/var/empty", script], input=body, capture_output=True, text=True, timeout=GATE_TIMEOUT_S,
                              cwd=payload.get("cwd") if isinstance(payload.get("cwd"), str) and os.path.isdir(payload["cwd"]) else None)
    except (subprocess.TimeoutExpired, OSError) as exc:
        log_failure(harness, "%s %s" % (name, type(exc).__name__))
        if payload.get("tool_name") in ARTIFACT_TOOLS:
            return "shartifact-vouch gate: the check did not finish (%s); the shartifacts publish is refused." % type(exc).__name__
        return None
    if done.returncode == 2:
        return done.stderr.strip() or "refused by %s" % name
    if done.returncode != 0 and payload.get("tool_name") in ARTIFACT_TOOLS:
        # the vouch gate fails closed: an import error or a crash (exit 1) on a publish is a refusal, not a pass
        log_failure(harness, "%s exited %d" % (name, done.returncode))
        return "shartifact-vouch gate: the check failed (exit %d); the shartifacts publish is refused." % done.returncode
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


def gate(harness, raw):
    try:
        payload = parse_payload(harness, raw)
    except (ValueError, KeyError, RecursionError) as exc:
        log_failure(harness, "could not map the payload (%s)" % type(exc).__name__)
        return answer_gate(harness, "Vouch check refused the call. Retry with a complete JSON tool call.")
    return answer_gate(harness, run_gate(harness, payload) if payload else None)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="vouch_adapter.py")
    parser.add_argument("--harness", required=True, choices=("cursor", "antigravity", "pi", "codex"))
    args = parser.parse_args(argv)
    try:
        raw = sys.stdin.read()
        text, code = gate(args.harness, raw)
    except Exception as exc:
        log_failure(args.harness, "adapter crashed (%s)" % type(exc).__name__)
        text, code = answer_gate(args.harness, "Vouch check failed. Restore vouch_adapter.py from dotfiles and retry.")
    if text:
        print(text)
    return code


if __name__ == "__main__":
    sys.exit(main())
