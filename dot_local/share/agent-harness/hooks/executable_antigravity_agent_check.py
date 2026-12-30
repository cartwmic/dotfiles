#!/usr/bin/env python3
"""Antigravity (agy) Stop hook: run `agent-check stop` on the agent's last reply and, when it refuses, ask agy to keep going once. Personal profile only.

agy sends one JSON object on stdin when the agent is about to stop (observed on agy 1.5, one real turn):
{"hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL", "continuationActive": false, "conversationId": "...", "executionNum": 0,
"transcriptPath": ".../transcript_full.jsonl", "lastUserInput": "...", "cwd": "...", ...}. There is NO field with the reply text: it is the last
`source: MODEL, type: PLANNER_RESPONSE` step of the transcript file, which is already written when the hook runs. Only a normal finish
(terminationReason NO_TOOL_CALL) is checked; an error, a cancel or a limit is left alone.
A reply that follows our own "keep going" is sent to agent-check with `stop_hook_active: true`, so Stop rules log pass-retry and never loop. agy documents `continuationActive` for that, but on agy 1.5 it stayed false on every continued stop
(observed: three Stop payloads of one turn read executionNum 0, 1, 2 and continuationActive false, false, false), so `executionNum > 0` counts too.
Answer, always one JSON object on stdout and exit 0:
  agent-check refused (exit 2)   {"decision": "continue", "reason": <agent-check's message>}
  anything else                  {}: a pass, a counted or let-through result, an off switch, a missing agent-check or transcript, a timeout, an error here.
It fails open, like the other hooks. The kill switches and the modes live in agent-check itself (CONTRACT.md); this file knows none of them.
"""
import json
import os
import subprocess
import sys

TAIL_BYTES = 2_000_000  # the reply is at the end of the transcript; a long run's file is not read whole
TIMEOUT = 25


def agent_check_bin():
    return os.environ.get("AGENT_CHECK_BIN") or os.path.join(os.path.expanduser("~"), ".local/bin/agent-check")


def last_reply(path):
    """The text of the last model reply after the last user message, or None: a transcript that is missing, unreadable or has no reply yet."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            f.seek(max(0, size - TAIL_BYTES))
            chunk = f.read()
    except OSError:
        return None
    lines = chunk.decode("utf-8", "replace").splitlines()
    if size > TAIL_BYTES and lines:
        lines = lines[1:]  # the first line of a mid-file read is cut
    steps = {}
    for line in lines:
        try:
            step = json.loads(line)
        except ValueError:
            continue
        if isinstance(step, dict) and isinstance(step.get("step_index"), int):
            steps[step["step_index"]] = step  # a repeated step_index: the last line wins
    reply = None
    for index in sorted(steps):
        step = steps[index]
        if step.get("source") == "USER_EXPLICIT":
            reply = None
        elif step.get("source") == "MODEL" and step.get("type") == "PLANNER_RESPONSE" and isinstance(step.get("content"), str) and step["content"].strip():
            reply = step["content"]
    return reply


def continuing(data):
    """True when this stop follows a Stop hook's own "continue" in the same turn."""
    execution = data.get("executionNum")
    return bool(data.get("continuationActive")) or (isinstance(execution, int) and not isinstance(execution, bool) and execution > 0)


def decide(raw):
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get("hookEventName") != "Stop" or data.get("terminationReason") != "NO_TOOL_CALL":
        return {}
    path = data.get("transcriptPath")
    text = last_reply(path) if isinstance(path, str) else None
    if not text:
        return {}
    is_retry = continuing(data)
    if not is_retry:
        try:
            clients_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "workflow_clients")
            if clients_dir not in sys.path:
                sys.path.insert(0, clients_dir)
            import main_reply_guard
            guard_reason = main_reply_guard.check_main_reply(text)
            if guard_reason:
                return {"decision": "continue", "reason": guard_reason}
        except Exception:
            pass
    session = data.get("conversationId") if isinstance(data.get("conversationId"), str) else ""
    payload = {"hook_event_name": "Stop", "session_id": session, "last_assistant_message": text, "stop_hook_active": is_retry}
    stdin = json.dumps(payload)
    result = subprocess.run([agent_check_bin(), "stop"], input=stdin, capture_output=True, text=True, timeout=TIMEOUT)
    if result.returncode == 2 and result.stderr.strip():
        return {"decision": "continue", "reason": result.stderr.strip()}
    return {}


def main():
    try:
        answer = decide(sys.stdin.read())
    except Exception:
        answer = {}
    print(json.dumps(answer))
    return 0


if __name__ == "__main__":
    sys.exit(main())
