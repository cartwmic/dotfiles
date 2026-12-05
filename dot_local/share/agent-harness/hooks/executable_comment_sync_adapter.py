#!/usr/bin/env python3
"""One adapter that puts the Claude-shaped comment-sync hooks and the shartifacts vouch gate on the other harnesses (personal profile only).

  comment_sync_adapter.py --harness H            write-time gate: reads H's tool payload on stdin, maps it to the Claude shape
                                                 {tool_name, tool_input, cwd}, runs hooks/comment_sync_gate.py and then hooks/shartifact_vouch_gate.py (both beside this file)
                                                 and answers in H's deny form
  comment_sync_adapter.py --harness H --event inject   turn start: runs hooks/comment_sync_inject.py and answers with the unread owner comments in H's context form

H and what each one sends and wants (observed or inferred is recorded in docs/gate-coverage.md, section "Comment-sync and the vouch gate on the other harnesses"):
  cursor        preToolUse. tool_name Shell | MCP:<tool> (no server name) | CallDynamicTool (tool_input.namespace, toolName, arguments); deny is {"permission":"deny",...} on stdout, exit 0;
                no opinion is exit 1 with no output (the adapter never answers allow, as cursor/hooks/browse_only_guard.py). beforeSubmitPrompt inject: {"additional_context": ...}.
  antigravity   PreToolUse. toolCall {name: run_command, args: {CommandLine}}, cwd; deny is {"decision":"deny","reason":...}, otherwise {"decision":"allow"}. agy has no hook for an MCP call and no
                documented way to add context, so the MCP part of both hooks and the inject do not exist there (a documented gap).
  vibe          pre_tool. tool_name `<group>.<tool>`; only the leaf after the last dot is read (`bash`, `write_file`, `search_replace`, `create_artifact`, ...); tool_input, cwd;
                deny is {"decision":"deny","reason":...} and exit 0.
                pre_agent inject: {"hook_specific_output": {"additional_context": ...}}.
  pi, codex     the extension (Pi) or the frozen command (Codex) already sends the Claude shape; deny is exit 2 and the reason on stderr. inject prints the Claude-shaped hookSpecificOutput as it is.

A tool this adapter does not decide (another tool, garbage input, a missing gate script) is passed, with no output where the harness wants none. The comment-sync gate fails open here, as the other
adapters do. The vouch gate does not: a timeout or a crash on a shartifacts create/update call is a refusal. Every decision is logged by the gate scripts themselves (guard.jsonl, comment-sync.jsonl);
this file only logs a mapping failure, one line in guard.jsonl as rule `comment-sync-adapter`.
"""
import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
GATES = ("comment_sync_gate.py", "shartifact_vouch_gate.py")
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
    if harness == "vibe":
        name = data.get("tool_name")
        if not isinstance(name, str):
            return None
        leaf = name.split(".")[-1]
        tool_input = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
        if leaf in ("bash", "process_start"):  # process_start is how Vibe starts a background command
            return {"tool_name": "Bash", "tool_input": tool_input, "cwd": cwd}
        if leaf in SERVER_OF:
            return {"tool_name": "mcp__%s__%s" % (SERVER_OF[leaf], leaf), "tool_input": tool_input, "cwd": cwd}
        if leaf in ("write_file", "search_replace"):
            return {"tool_name": "Write", "tool_input": {"file_path": tool_input.get("path") or tool_input.get("file_path")}, "cwd": cwd}
        return None
    return None


def log_failure(harness, why):
    path = os.environ.get("AGENT_HARNESS_GUARD_LOG") or os.path.join(os.path.expanduser("~"), ".local/state/agent-harness/guard.jsonl")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a") as handle:
            handle.write(json.dumps({"ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "action": "error", "rule": "comment-sync-adapter", "tool": harness, "reason": why}) + "\n")
    except OSError:
        pass


def run_gates(harness, payload):
    """None to pass, or the refusal text of the first gate that refuses."""
    body = json.dumps(payload)
    for name in GATES:
        script = os.path.join(HERE, name)
        if not os.path.isfile(script):
            continue  # a missing gate script must not read as a refusal (python exits 2 for a file it cannot open)
        try:
            done = subprocess.run([sys.executable, "-I", "-X", "pycache_prefix=/var/empty", script], input=body, capture_output=True, text=True, timeout=GATE_TIMEOUT_S,
                                  cwd=payload.get("cwd") if isinstance(payload.get("cwd"), str) and os.path.isdir(payload["cwd"]) else None)
        except (subprocess.TimeoutExpired, OSError) as exc:
            log_failure(harness, "%s %s" % (name, type(exc).__name__))
            if name == "shartifact_vouch_gate.py" and payload.get("tool_name") in ARTIFACT_TOOLS:
                return "shartifact-vouch gate: the check did not finish (%s); the shartifacts publish is refused." % type(exc).__name__
            continue
        if done.returncode == 2:
            return done.stderr.strip() or "refused by %s" % name
        if done.returncode != 0 and name == "shartifact_vouch_gate.py" and payload.get("tool_name") in ARTIFACT_TOOLS:
            # the vouch gate fails closed: an import error or a crash (exit 1) on a publish is a refusal, not a pass
            log_failure(harness, "%s exited %d" % (name, done.returncode))
            return "shartifact-vouch gate: the check failed (exit %d); the shartifacts publish is refused." % done.returncode
    return None


def answer_gate(harness, refusal):
    """(stdout text, exit code) in the harness's own form."""
    if harness == "cursor":
        return (json.dumps({"permission": "deny", "user_message": refusal, "agent_message": refusal}), 0) if refusal else ("", 1)
    if harness in ("antigravity", "vibe"):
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
            refusal = run_gates(harness, payload)
        except Exception as exc:  # a fault here fails open, except for a shartifacts publish, which fails closed
            log_failure(harness, "gates crashed (%s)" % type(exc).__name__)
            if payload.get("tool_name") in ARTIFACT_TOOLS:
                refusal = "shartifact-vouch gate: the check crashed (%s); the shartifacts publish is refused." % type(exc).__name__
    return answer_gate(harness, refusal)


def inject(harness, raw):
    try:
        data = json.loads(raw) if raw.strip() else {}
        roots = data.get("workspace_roots") if isinstance(data, dict) else None  # Cursor starts its hooks outside the workspace
        root = roots[0] if isinstance(roots, list) and roots and isinstance(roots[0], str) and roots[0] else None
        cwd = data.get("cwd") if isinstance(data, dict) and isinstance(data.get("cwd"), str) and data.get("cwd") else (root or os.getcwd())
    except ValueError:
        cwd = os.getcwd()
    script = os.path.join(HERE, "comment_sync_inject.py")
    if not os.path.isfile(script):
        return "", 0
    try:
        done = subprocess.run([sys.executable, "-I", "-X", "pycache_prefix=/var/empty", script], input=json.dumps({"cwd": cwd}), capture_output=True, text=True, timeout=GATE_TIMEOUT_S,
                              cwd=cwd if os.path.isdir(cwd) else None, env=dict(os.environ, COMMENT_SYNC_VIA=harness))  # the injector logs which harness it served
        out = json.loads(done.stdout) if done.stdout.strip() else None
        context = out["hookSpecificOutput"]["additionalContext"] if out else ""
    except (subprocess.TimeoutExpired, OSError, ValueError, KeyError, TypeError) as exc:
        log_failure(harness, "inject failed (%s)" % type(exc).__name__)
        return "", 0
    if not context:
        return "", 0
    if harness == "cursor":
        return json.dumps({"continue": True, "additional_context": context}), 0
    if harness == "vibe":
        return json.dumps({"hook_specific_output": {"additional_context": context}}), 0
    return done.stdout.strip(), 0  # pi, codex: the Claude shape as it is


def main(argv=None):
    parser = argparse.ArgumentParser(prog="comment_sync_adapter.py")
    parser.add_argument("--harness", required=True, choices=("cursor", "antigravity", "vibe", "pi", "codex"))
    parser.add_argument("--event", choices=("gate", "inject"), default="gate")
    args = parser.parse_args(argv)
    try:
        raw = sys.stdin.read()
        text, code = (inject if args.event == "inject" else gate)(args.harness, raw)
    except Exception as exc:  # fails open: a fault in this file lets the call run
        log_failure(args.harness, "adapter crashed (%s)" % type(exc).__name__)
        text, code = ("{\"decision\": \"allow\"}", 0) if args.harness in ("antigravity", "vibe") and args.event == "gate" else ("", 1 if args.harness == "cursor" and args.event == "gate" else 0)
    if text:
        print(text)
    return code


if __name__ == "__main__":
    sys.exit(main())
