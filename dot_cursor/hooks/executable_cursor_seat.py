#!/usr/bin/env python3
"""Cursor seat binding: the seat a Cursor conversation runs as, set by its first prompt, and the preToolUse gate that enforces it.

  cursor_seat.py bind    beforeSubmitPrompt. Line one of the prompt binds the conversation, once. "Seat: <role>" (also the
                         "Seat: Lead. Model: ..." and "Seat: Reviewer — <model>" forms) binds that seat. No Seat line binds the owner
                         (a person's own session). Malformed headers (including markup or a missing colon) bind "broken".
                         A later prompt cannot turn that binding into an owner.
  cursor_seat.py guard   preToolUse, every tool. No binding, or a broken one: deny. Owner: the shell returns exit 1, no output (Cursor's own approval).
                         A seat: seat_guard.py runs with COORDINATOR_SEAT and --seat both set from the binding, never from the payload.

On personal desktops, chezmoi installs this file at ~/.cursor/hooks/cursor_seat.py. The hook template registers both
commands only when cursorSeatHooks is true. The guard loads seat_guard.py from ~/.local/share/agent-harness/seats.
Bindings: <XDG_STATE_HOME>/agent-harness/cursor-seats/<sha256 of conversation_id>.json, published write-once with os.link.
Log: seat_guard's log. kind "bind" per prompt, kind "gate" for owner handoffs and local denials; seat_guard writes its own "tool" lines.
Exit 1 means "no opinion" to Cursor, so a fault answers deny. The template's guard command wraps this file so a
missing file or a traceback also answers deny.
"""
import sys

sys.dont_write_bytecode = sys.pycache_prefix is None  # as seat_guard.py: no __pycache__ in the deployed folder

import hashlib
import json
import os
import re
import io
import tempfile
import time
import uuid

SEATS = os.path.join(os.path.expanduser("~"), ".local", "share", "agent-harness", "seats")
if SEATS not in sys.path:  # python3 -I drops the script folder from sys.path; seat_guard.py lives with the seats
    sys.path.insert(0, SEATS)

CONTINUE = '{"continue": true}\n'  # the bind answer: the prompt always goes on (as comment_sync_adapter.py's inject answer)

DECLARATION = re.compile(r"Seat:\s*([A-Za-z][A-Za-z0-9_-]*)(?:[\s,:—–.-].*)?", re.IGNORECASE)
SEAT_ATTEMPT = re.compile(r"[^A-Za-z]*seat(?=$|[^A-Za-z0-9])", re.IGNORECASE)
SEAT_SENTENCE = re.compile(r"(?i:seat)\s+([a-z]+)\s+[A-Za-z][^:=：]*")


def store_dir():
    state = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(state, "agent-harness", "cursor-seats")


def binding_path(conversation):
    return os.path.join(store_dir(), hashlib.sha256(conversation.encode("utf-8")).hexdigest() + ".json")


def publish_once(conversation, binding):
    """Write the binding in full to a temp file, then name it with os.link. link fails if the name exists, so the first binding wins
    and no reader sees a partly written file. False when the conversation already has a binding."""
    directory = store_dir()
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-")  # mode 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(binding, fh)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.link(tmp, binding_path(conversation))
        except FileExistsError:
            return False
        return True
    finally:
        os.unlink(tmp)


def read_binding(conversation):
    """(kind, role): ("unregistered", None) with no file, ("broken", None) when the file does not read as a binding, else
    ("owner", None) or ("role", <role>)."""
    try:
        with open(binding_path(conversation), encoding="utf-8") as fh:
            binding = json.load(fh)
    except FileNotFoundError:
        return "unregistered", None
    except (OSError, ValueError):
        return "broken", None
    kind = binding.get("kind") if isinstance(binding, dict) else None
    if binding == {"kind": "owner"}:
        return "owner", None
    if kind == "role" and isinstance(binding.get("role"), str) and re.fullmatch(r"[a-z][a-z0-9_-]*", binding["role"]):
        return "role", binding["role"]
    return "broken", None


def parse_prompt(prompt):
    """Only an exact header grants a role. A malformed header must never select the owner."""
    if not isinstance(prompt, str):
        return "broken", None
    line = prompt.split("\n", 1)[0].strip(" \t\r\ufeff")
    found = DECLARATION.fullmatch(line)
    if found:
        return "role", found.group(1).lower()
    if not SEAT_ATTEMPT.match(line):
        return "owner", None
    # Distinguish "Seat the guests ..." from "Seat Scout ..." without copying the role list.
    sentence = SEAT_SENTENCE.fullmatch(line)
    if sentence:
        try:
            import seat_policy
            roles = seat_policy.load()["seats"]
        except (ImportError, OSError, ValueError, KeyError, TypeError):
            return "broken", None
        if isinstance(roles, dict) and roles and sentence.group(1) not in roles:
            return "owner", None
    return "broken", None


def log(kind, started, **fields):
    """One line in seat_guard's log, with this file's fields. Never prompt text or tool input."""
    conversation = fields.pop("conversation_id", "")
    if conversation:
        fields["conversation"] = hashlib.sha256(conversation.encode()).hexdigest()[:16]
    row = dict(fields, id=str(uuid.uuid4()), ts=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               kind=kind, harness="cursor", duration_ms=round((time.monotonic() - started) * 1000, 3))
    try:
        import seat_guard
        seat_guard.write_log(dict(row, wall_ms=seat_guard.wall_ms()))
    except Exception:
        # Keep recording local decisions if the managed guard cannot load.
        try:
            path = os.environ.get("SEAT_GUARD_LOG") or os.path.join(os.path.dirname(store_dir()), "seat-guard.jsonl")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "a") as stream:
                stream.write(json.dumps(row) + "\n")
        except OSError:
            pass  # logging never changes the decision


def bind(raw, started):
    data = json.loads(raw)
    data = data if isinstance(data, dict) else {}
    conversation = data.get("conversation_id")
    kind, role = parse_prompt(data.get("prompt"))
    if not isinstance(conversation, str) or not conversation.strip():
        log("bind", started, conversation_id="", requested=kind, seat=role or "", outcome="no_conversation",
            reason="the payload names no conversation")
        return
    binding = {"kind": kind, "role": role} if role else {"kind": kind}
    if publish_once(conversation, binding):
        log("bind", started, conversation_id=conversation, requested=kind, seat=role or "", outcome="bound",
            reason="first prompt: bound as %s" % (role or kind))
        return
    stored, stored_role = read_binding(conversation)
    log("bind", started, conversation_id=conversation, requested=kind, seat=role or "", outcome="kept",
        reason="already bound as %s; this prompt asked for %s" % (stored_role or stored, role or kind))


def deny(rule, reason, conversation, tool, seat, started):
    log("gate", started, conversation_id=conversation, tool=tool, seat=seat, outcome="deny", rule=rule, reason=reason)
    print(json.dumps({"permission": "deny", "user_message": reason, "agent_message": reason}))
    return 0


def guard(raw, started):
    data = json.loads(raw)
    data = data if isinstance(data, dict) else {}
    conversation = data.get("conversation_id")
    tool = data.get("tool_name") if isinstance(data.get("tool_name"), str) else ""
    if not isinstance(conversation, str) or not conversation.strip():
        return deny("unregistered", "unregistered: the payload names no conversation", None, tool, "", started)
    kind, role = read_binding(conversation)
    if kind == "owner":
        log("gate", started, conversation_id=conversation, tool=tool, seat="", rule="owner", outcome="no_opinion")
        return 1  # no opinion: Cursor's own approval runs, as it does without this hook
    if kind == "role":
        import seat_guard
        os.environ["COORDINATOR_SEAT"] = role
        sys.stdin = io.StringIO(raw)
        return seat_guard.main(["--harness", "cursor", "--seat", role])
    if kind == "broken":
        return deny("broken", "broken: this conversation's seat binding cannot be read, or its first prompt had a Seat line that did not parse",
                    conversation, tool, "", started)
    return deny("unregistered", "unregistered: this conversation has no seat binding (its first prompt was not bound)", conversation, tool,
                "", started)


def main(argv):
    started = time.monotonic()
    if argv == ["bind"]:
        try:
            bind(sys.stdin.read(), started)
        except Exception as error:  # nothing is bound, so the guard denies this conversation as unregistered
            log("bind", started, outcome="error", reason=type(error).__name__)
            sys.stderr.write("cursor_seat: bind failed: %s\n" % type(error).__name__)
        sys.stdout.write(CONTINUE)  # the prompt always goes on; the guard, not this hook, decides the tools
        return 0
    try:
        if argv != ["guard"]:
            raise ValueError("usage: cursor_seat.py bind | guard")
        result = guard(sys.stdin.read(), started)
        if result == 1:
            # Only this explicit signal becomes a silent exit 1 in the shell.
            print("no-opinion")
        return result
    except Exception as error:  # a fault is a deny, never Cursor's exit 1 (no opinion)
        return deny("crash", "crash: %s" % type(error).__name__, None, None, "", started)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
