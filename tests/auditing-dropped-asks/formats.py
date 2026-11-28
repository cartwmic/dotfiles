"""Writes one made-up conversation in each of the five session formats, for test_readers.py. All text is made up.

An event is ("user", text), ("agent", text) or ("tool", name, args); `name` is `shell` (args `command`), `helper` (args `prompt`) or a tool name kept as it is.
`lines(kind, events)` returns the record lines of that format, each event one minute after the last, starting at START.
"""
import datetime
import json

START = datetime.datetime(2030, 1, 1, 10, 0, tzinfo=datetime.timezone.utc)
THREAD_SEND = "mcp__x__t3_thread_send"

CONVERSATION = [
    ("user", "Please make the nightly export run before the report job starts and tell me when it is done"),
    ("agent", "I will move the export before the report job and tell you when it is done."),
    ("tool", THREAD_SEND, {"threadId": "thread-1", "message": "Please move the export job first."}),
    ("tool", "helper", {"prompt": "Helper brief: keep the export first."}),
    ("tool", "shell", {"command": 'ledger decide "export order" --door two-way --why because'}),
    ("tool", "shell", {"command": "ls -la"}),
    ("user", "yes do that"),
    ("agent", "The export now runs first."),
]
EXPECT = {"user": 2, "lead": 2, "sent": 3, "candidate_statements": 2}


def iso(i):
    return (START + datetime.timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def ms(i):
    return int((START + datetime.timedelta(minutes=i)).timestamp() * 1000)


def j(**kw):
    return json.dumps(kw)


def claude(events):
    names = {"shell": "Bash", "helper": "Agent"}
    out = [j(type="summary", summary="made-up title", leafUuid="u0")]
    for i, e in enumerate(events):
        role = "user" if e[0] == "user" else "assistant"
        if e[0] == "tool":
            content = [{"type": "tool_use", "name": names.get(e[1], e[1]), "input": e[2]}]
        else:
            content = e[1] if role == "user" else [{"type": "text", "text": e[1]}]
        out.append(j(type=role, timestamp=iso(i), sessionId="s", message={"role": role, "content": content}))
    return out


def codex(events):
    names = {"shell": ("exec_command", lambda a: {"cmd": a["command"]}), "helper": ("spawn_agent", lambda a: {"message": a["prompt"]})}
    out = [j(timestamp=iso(0), type="session_meta", payload={"id": "t-1", "timestamp": iso(0), "cwd": "/work/project", "originator": "codex_cli", "cli_version": "0.0.0", "source": "cli"}),
           j(timestamp=iso(0), type="turn_context", payload={"cwd": "/work/project", "model": "made-up-model"})]
    for i, e in enumerate(events):
        if e[0] in ("user", "agent"):
            sub, role, kind = ("user_message", "user", "input_text") if e[0] == "user" else ("agent_message", "assistant", "output_text")
            out.append(j(timestamp=iso(i), type="response_item", payload={"type": "message", "role": role, "content": [{"type": kind, "text": e[1]}]}))
            out.append(j(timestamp=iso(i), type="event_msg", payload={"type": sub, "message": e[1]}))
        else:
            name, conv = names.get(e[1], (e[1], lambda a: a))
            out.append(j(timestamp=iso(i), type="response_item", payload={"type": "function_call", "name": name, "arguments": json.dumps(conv(e[2])), "call_id": f"c{i}"}))
            out.append(j(timestamp=iso(i), type="response_item", payload={"type": "function_call_output", "call_id": f"c{i}", "output": "made-up output"}))
    return out


def pi(events):
    names = {"shell": ("bash", lambda a: a), "helper": ("subagent", lambda a: {"agent": "", "task": a["prompt"]})}
    out = [j(type="session", version=3, id="s-1", timestamp=iso(0), cwd="/work/project"),
           j(type="model_change", id="m0", parentId=None, timestamp=iso(0), provider="made-up", modelId="made-up-model")]
    parent = "m0"
    for i, e in enumerate(events):
        eid = f"e{i}"
        if e[0] == "user":
            msg = {"role": "user", "content": e[1], "timestamp": ms(i)}
        elif e[0] == "agent":
            msg = {"role": "assistant", "content": [{"type": "text", "text": e[1]}], "timestamp": ms(i)}
        else:
            name, conv = names.get(e[1], (e[1], lambda a: a))
            msg = {"role": "assistant", "content": [{"type": "toolCall", "id": f"c{i}", "name": name, "arguments": conv(e[2])}], "timestamp": ms(i)}
        out.append(j(type="message", id=eid, parentId=parent, timestamp=iso(i), message=msg))
        parent = eid
    return out


def cursor(events):
    names = {"shell": "Shell", "helper": "Task"}
    out = []
    for i, e in enumerate(events):
        if e[0] == "user":
            out.append(j(role="user", type="message", timestamp=ms(i), message={"id": f"m{i}", "content": [{"type": "text", "text": f"<user_query>\n{e[1]}\n</user_query>"}]}))
        else:
            block = {"type": "text", "text": e[1]} if e[0] == "agent" else {"type": "tool_use", "id": f"c{i}", "name": names.get(e[1], e[1]), "input": e[2]}
            out.append(j(role="assistant", type="message", timestamp=ms(i), message={"id": f"m{i}", "content": [block]}))
    return out


def cursor_untimed(events):
    """The common Cursor shape: no type and no time on any line."""
    return [json.dumps({k: v for k, v in json.loads(l).items() if k not in ("type", "timestamp")}) for l in cursor(events)]


def antigravity(events):
    names = {"shell": ("run_command", lambda a: {"CommandLine": a["command"]}), "helper": ("invoke_subagent", lambda a: {"Prompt": a["prompt"]})}
    out = []
    for i, e in enumerate(events):
        base = {"step_index": i * 2, "status": "DONE", "created_at": iso(i)}
        if e[0] == "user":
            out.append(json.dumps({**base, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": e[1]}))
        elif e[0] == "agent":
            out.append(json.dumps({**base, "type": "PLANNER_RESPONSE", "source": "MODEL", "content": e[1]}))
        else:
            name, conv = names.get(e[1], (e[1], lambda a: a))
            out.append(json.dumps({**base, "type": "RUN_COMMAND", "source": "MODEL", "content": "", "tool_calls": [{"name": name, "args": conv(e[2])}]}))
            out.append(json.dumps({"step_index": i * 2 + 1, "type": "VIEW_FILE", "source": "MODEL", "status": "DONE", "created_at": iso(i), "content": "made-up output"}))
    return out


WRITERS = {"claude": claude, "codex": codex, "pi": pi, "cursor": cursor, "antigravity": antigravity}


def lines(kind, events=CONVERSATION):
    return WRITERS[kind](events)
