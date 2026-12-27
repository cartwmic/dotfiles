#!/usr/bin/env python3
"""Cursor relay for `agent-check stop` (personal profile only; closes dotfiles#1334).

Cursor has no turn-end hook that carries both the reply text and the power to continue: `afterAgentResponse` has the text (stdin `text`, with
`conversation_id` and `generation_id`) but cannot block, and `stop` can answer {"followup_message": ...} but has no text. The relay uses five events:

  cursor_agent_check.py after-edit       saves a scrubbed repository edit for the generation.
  cursor_agent_check.py post-tool        saves evidence of completed commands, board creations and launches.
  cursor_agent_check.py child-stop       moves completed child evidence to its parent generation.
  cursor_agent_check.py after-response   saves `text` to <state>/cursor-reply/<conversation_id>--<generation_id>.txt (atomic, mode 0600), prints {}.
  cursor_agent_check.py stop             reads that file, runs `agent-check stop --deadline 20` on it, and when agent-check refuses prints
                                         {"followup_message": <agent-check's message>}, which Cursor queues as the next prompt. Otherwise prints {}.

Read from the installed bundle (cursor-agent 2026.12.02), not yet seen in a logged-in turn: both payloads carry the same `generation_id` for one turn
(one variable feeds both calls); Cursor starts `afterAgentResponse` without waiting for it, so `stop` can run first and polls for the file; a hook
entry takes `timeout` in seconds; several `stop` hooks are merged. `stop` carries `status` (completed|aborted|error) and `loop_count` (0 on the first stop of a turn).

`stop` checks the cheap cases first and polls only when it must:
  status is not "completed"   remove any reply file, miss `not-completed`, print {}.            (no wait)
  loop_count > 0              use the same wait for the follow-up and set stop_hook_active true.
  otherwise                   poll up to 3 s (CURSOR_AGENT_CHECK_WAIT_S) for this turn's file; missing: use the final completed reply in the active Cursor run if available, otherwise miss `no-reply-file`, or `generation-mismatch` when the
                              conversation has a reply file under another generation id (so a key mismatch is not mistaken for a missing reply); print {}.
Refusal: agent-check exit 2 AND stderr has a line starting `agent-check [<rule> / playbook:` for one of the four rules. Any other exit 2 (usage text of an old
binary that rejects --deadline) or any other non-zero exit is a miss `bad-exit`, never a followup: a failed check must not become a prompt.
The deadline is CURSOR_AGENT_CHECK_DEADLINE_S (default 20); the subprocess is killed 3 s after it. 3 s wait + 20 s + 3 s = 26 s, inside the `stop` entry's timeout of 30.

Always prints exactly one JSON object and exits 0 (fails open). Every miss is one line in <state>/agent-check-adapter.jsonl:
{ts, adapter: "cursor", event, conversation_id (sanitised), reason, ...}. The reply text is never logged. The state directory follows agent_check/adapters/storage.py
(AGENT_OPS_STATE_DIR, else XDG_STATE_HOME/agent-ops, else ~/.local/state/agent-ops); tests/cursor pins the two together.
Kill switches and modes live in agent-check (agent_check/CONTRACT.md); this file knows none of them. `AGENT_CHECK_BIN` overrides the binary (tests).
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

RULES = ("unverified-assertion", "quantitative-show-work", "intent-preservation", "empty-promise")
REFUSAL_RE = re.compile(r"^agent-check \[(?:%s) / playbook:" % "|".join(re.escape(r) for r in RULES), re.MULTILINE)
DEFAULT_DEADLINE_S = 20.0
KILL_SLACK_S = 3.0
DEFAULT_WAIT_S = 3.0
POLL_S = 0.1
KEEP_S = 24 * 3600


def state_dir():
    env = os.environ.get("AGENT_OPS_STATE_DIR")
    if env:
        return Path(env)
    xdg = os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state"))
    return Path(xdg) / "agent-ops"


def agent_check_bin():
    return os.environ.get("AGENT_CHECK_BIN") or os.path.join(os.path.expanduser("~"), ".local/bin/agent-check")


# Background agents send an empty generation_id on both events; both hooks then use this one name, so the reply file is still found.
NO_GENERATION = "none"


def safe(value):
    """An id as a file-name part: letters, digits, `_` and `-` only, at most 64 characters."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(value or ""))[:64]


def env_float(name, default):
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


def miss(event, conversation, reason, **extra):
    """One line in agent-check-adapter.jsonl. Never the reply text. A log that cannot be written changes nothing."""
    entry = {"ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00"), "adapter": "cursor", "event": event,
             "conversation_id": safe(conversation), "reason": reason, **extra}
    try:
        path = state_dir() / "agent-check-adapter.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, separators=(",", ":")) + "\n")
    except OSError:
        pass


def reply_dir():
    return state_dir() / "cursor-reply"


def reply_path(conversation, generation):
    return reply_dir() / f"{safe(conversation)}--{safe(generation)}.txt"


def prune(directory):
    """Delete reply files (and stray temp files) older than a day."""
    cutoff = time.time() - KEEP_S
    for item in directory.iterdir():
        try:
            if item.is_file() and item.stat().st_mtime < cutoff:
                item.unlink()
        except OSError:
            pass


def after_response(data):
    text, conversation, generation = data.get("text"), data.get("conversation_id"), data.get("generation_id") or NO_GENERATION
    if not isinstance(text, str) or not conversation:
        miss("after-response", conversation, "bad-json")
        return {}
    return save_private(reply_path(conversation, generation), text)


def save_private(path, text):
    directory = reply_dir()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    prune(directory)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-", suffix=".part")  # 0600; a reader never opens a ".tmp-" name
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return {}


def turn_prefix(generation):
    return hashlib.sha256(generation.encode()).hexdigest()


def take_tools(generation):
    tools = []
    for path in reply_dir().glob(turn_prefix(generation) + "-*.edit"):
        try:
            tools.extend(json.loads(path.read_text(encoding="utf-8")))
        finally:
            remove(path)
    return tools


def save_tools(event, data):
    generation = data.get("generation_id")
    if not generation:
        return {}
    if event == "child-stop":
        tools = []
        for child in {data.get("subagent_id"), data.get("child_conversation_id")} - {None, "", generation}:
            tools.extend(take_tools(child))
        if data.get("status") != "completed":
            return {}
        if data.get("modified_files") and not any(tool and tool["name"] == "edit" for tool in tools):
            tools.append(None)
    else:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        try:
            from agent_check.adapters.turn_evidence import cursor_completed_tool
        finally:
            sys.path.pop(0)
        tool = cursor_completed_tool(data)
        tools = [tool] if tool else []
    if not tools:
        return {}
    prefix = turn_prefix(generation)
    return save_private(reply_dir() / f"{prefix}-{os.urandom(12).hex()}.edit", json.dumps(tools))


def remove(path):
    try:
        path.unlink()
    except OSError:
        pass


def wait_for(path, seconds):
    deadline = time.monotonic() + seconds
    while True:
        if path.is_file():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(POLL_S)


def run_check(conversation, generation, text, active, tools):
    """Run `agent-check stop` and return the hook answer. Anything but a recognised refusal is {} (and a miss when it was an error)."""
    deadline = env_float("CURSOR_AGENT_CHECK_DEADLINE_S", DEFAULT_DEADLINE_S)
    payload = {"hook_event_name": "Stop", "session_id": str(conversation), "turn_id": str(generation),
               "last_assistant_message": text, "stop_hook_active": active, "completed_tools": tools}
    stdin = json.dumps(payload)
    try:
        done = subprocess.run([agent_check_bin(), "stop", "--deadline", f"{deadline:g}"], input=stdin, capture_output=True, text=True,
                              timeout=deadline + KILL_SLACK_S, env={**os.environ, "AGENT_CHECK_HARNESS": "cursor"})
    except subprocess.TimeoutExpired:
        miss("stop", conversation, "subprocess-timeout", deadline_s=deadline)
        return {}
    except OSError as exc:
        miss("stop", conversation, "bad-exit", exit=None, detail=f"cannot run agent-check: {type(exc).__name__}")
        return {}
    if done.returncode == 0:
        return {}
    if done.returncode == 2 and REFUSAL_RE.search(done.stderr or ""):
        return {"followup_message": done.stderr.strip()}
    miss("stop", conversation, "bad-exit", exit=done.returncode, stderr_head=(done.stderr or "").strip()[:80])
    return {}


def stop(data):
    conversation, generation = data.get("conversation_id"), data.get("generation_id") or NO_GENERATION
    if not conversation:
        miss("stop", conversation, "bad-json")
        return {}
    path = reply_path(conversation, generation)
    tools = take_tools(generation) if generation != NO_GENERATION else None
    if tools and None in tools:
        miss("stop", conversation, "missing-child-edit")
        tools = None
    if data.get("status") != "completed":
        remove(path)
        miss("stop", conversation, "not-completed", status=str(data.get("status"))[:20])
        return {}
    loop = data.get("loop_count")
    active = isinstance(loop, int) and not isinstance(loop, bool) and loop > 0
    if not wait_for(path, env_float("CURSOR_AGENT_CHECK_WAIT_S", DEFAULT_WAIT_S)):
        others = [p for p in reply_dir().glob(f"{safe(conversation)}--*.txt")] if reply_dir().is_dir() else []
        if others:
            miss("stop", conversation, "generation-mismatch", other_files=len(others))
        else:
            sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
            try:
                from agent_check.adapters.turn_evidence import LiveTurnEvidenceAdapter
            finally:
                sys.path.pop(0)
            text = LiveTurnEvidenceAdapter(session=conversation).cursor_reply()
            if text.strip():
                return run_check(conversation, generation, text, active, tools)
            miss("stop", conversation, "no-reply-file")
        return {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    finally:
        remove(path)
    return run_check(conversation, generation, text, active, tools)


def main(argv):
    event = argv[1] if len(argv) > 1 else ""
    conversation = None
    try:
        data = json.loads(sys.stdin.read())
        if not isinstance(data, dict):
            raise ValueError("payload is not an object")
        conversation = data.get("conversation_id")
        if event == "after-response":
            answer = after_response(data)
        elif event in ("after-edit", "post-tool", "child-stop"):
            answer = save_tools(event, data)
        elif event == "stop":
            answer = stop(data)
        else:
            answer = {}
    except ValueError:  # includes json.JSONDecodeError
        miss(event or "unknown", conversation, "bad-json")
        answer = {}
    except Exception as exc:
        miss(event or "unknown", conversation, "internal-error", detail=type(exc).__name__)
        answer = {}
    print(json.dumps(answer))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
