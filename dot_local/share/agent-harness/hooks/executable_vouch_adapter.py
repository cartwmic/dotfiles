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
ARTIFACT_TOOLS = ("mcp__shartifacts__create_artifact", "mcp__shartifacts__update_artifact")
# Cursor names a direct MCP call `MCP:<tool>` without the server. These tool names are the ones of the shartifacts and Plane MCP servers this adapter cares about.
SERVER_OF = {"create_artifact": "shartifacts", "update_artifact": "shartifacts", "page": "plane"}


def claude_shaped(harness, data):
    """The Claude-shaped {tool_name, tool_input, cwd} of one harness's tool payload, or None when this adapter does not decide that call."""
    if not isinstance(data, dict):
        return None
    cwd = data.get("cwd") if isinstance(data.get("cwd"), str) and data.get("cwd") else None
    if harness in ("pi", "codex"):
        return data if isinstance(data.get("tool_name"), str) else None
    if harness == "cursor":
        name, tool_input = data.get("tool_name"), data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
        if name == "Shell":
            return {"tool_name": "Bash", "tool_input": tool_input, "cwd": cwd or tool_input.get("cwd")}
        if name in ("Write", "Edit"):
            return {"tool_name": name, "tool_input": tool_input, "cwd": cwd}
        if isinstance(name, str) and name.startswith("MCP:"):
            tool = name[len("MCP:"):]
            return {"tool_name": "mcp__%s__%s" % (SERVER_OF[tool], tool), "tool_input": tool_input, "cwd": cwd} if tool in SERVER_OF else None
        if name == "CallDynamicTool":
            namespace, tool = tool_input.get("namespace"), tool_input.get("toolName")
            arguments = tool_input.get("arguments")
            if isinstance(arguments, str):  # some Cursor builds send the arguments as a JSON string
                try:
                    arguments = json.loads(arguments)
                except ValueError:
                    arguments = None
            if isinstance(namespace, str) and isinstance(tool, str):
                name = "mcp__%s__%s" % (namespace, tool)
                if not isinstance(arguments, dict):
                    # unreadable arguments on a publish fail closed: this stand-in is a sign-off title with no vouched content, so the vouch gate refuses it
                    arguments = {"id": "unreadable", "title": "unreadable report"} if name in ARTIFACT_TOOLS else {}
                return {"tool_name": name, "tool_input": arguments, "cwd": cwd}
        return None
    if harness == "antigravity":
        call = data.get("toolCall")
        args = call.get("args") if isinstance(call, dict) else None
        command = args.get("CommandLine") if isinstance(args, dict) else None
        if isinstance(call, dict) and call.get("name") == "run_command" and isinstance(command, str) and command.strip():
            return {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": cwd}
        return None
    return None


def log_failure(harness, why):
    path = os.environ.get("AGENT_HARNESS_GUARD_LOG") or os.path.join(os.path.expanduser("~"), ".local/state/agent-harness/guard.jsonl")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a") as handle:
            handle.write(json.dumps({"ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "action": "error", "rule": "vouch-adapter", "tool": harness, "reason": why}) + "\n")
    except OSError:
        pass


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
        payload = claude_shaped(harness, json.loads(raw))
    except (ValueError, KeyError) as exc:
        log_failure(harness, "could not map the payload (%s)" % type(exc).__name__)
        payload = None
    refusal = None
    if payload:
        try:
            refusal = run_gate(harness, payload)
        except Exception as exc:  # a fault here fails open, except for a shartifacts publish, which fails closed
            log_failure(harness, "gates crashed (%s)" % type(exc).__name__)
            if payload.get("tool_name") in ARTIFACT_TOOLS:
                refusal = "shartifact-vouch gate: the check crashed (%s); the shartifacts publish is refused." % type(exc).__name__
    return answer_gate(harness, refusal)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="vouch_adapter.py")
    parser.add_argument("--harness", required=True, choices=("cursor", "antigravity", "pi", "codex"))
    args = parser.parse_args(argv)
    try:
        raw = sys.stdin.read()
        text, code = gate(args.harness, raw)
    except Exception as exc:  # fails open: a fault in this file lets the call run
        log_failure(args.harness, "adapter crashed (%s)" % type(exc).__name__)
        text, code = ("{\"decision\": \"allow\"}", 0) if args.harness == "antigravity" else ("", 1 if args.harness == "cursor" else 0)
    if text:
        print(text)
    return code


if __name__ == "__main__":
    sys.exit(main())
