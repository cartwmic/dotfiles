"""Cursor agent transcripts: `~/.cursor/projects/<project folder>/agent-transcripts/<id>/<id>.jsonl` (older Cursor wrote `agent-transcripts/<id>.jsonl`;
on macOS the projects folder can sit under `~/Library/Application Support/Cursor/`). One JSON object per line.

Two shapes are read, both from third-party descriptions, never from a real session here:
  A  `{"role":"user"|"assistant","message":{"content":[{"type":"text","text":...},{"type":"tool_use","name":...,"input":{...}}]}}` with no time on any line
     (agentgrep's Cursor CLI page and clickety-clacks/engram issue 19).
  B  the same plus `"type":"message"`, `"timestamp"` (epoch milliseconds or ISO), `parentMessageId`, `isSidechain` and `tool_result` blocks, taken from Cursor 3.5.38
     (agitHQ/agit pull request 118, `src/adapters/cursor.ts`).
A shape-A file has no times, so a windowed cut of it is refused by the cutter; `--whole-session` cuts it whole.
The user's turn comes wrapped in `<user_query>...</user_query>`; the wrapper is removed. Notices the harness injects are wrapped the same way and cannot be told
from the owner's words here, so they reach the readers as statements.
"""
import re

from .shape import Reader, Refuse, make, other, parse_time, text_blocks

WRAP = re.compile(r"\A\s*<user_query>\s*(.*?)\s*</user_query>\s*\Z", re.S)
SHELL = {"Shell", "run_terminal_command", "run_terminal_cmd", "Bash"}
HELPER = {"Task", "Subagent"}


class Cursor(Reader):
    kind = "cursor"
    source = "Cursor agent-transcripts as described by agentgrep, engram and agit (Cursor 3.5.38)"

    def claims(self, objs):
        return any(o.get("role") in ("user", "assistant") and isinstance(o.get("message"), dict) and "content" in o["message"] and o.get("type") in (None, "message") for o in objs)

    def entries(self, n, d):
        role = d.get("role")
        if role is None and d.get("type") == "turn_ended":
            yield other(n, "cursor:turn_ended")
            return
        if role not in ("user", "assistant"):
            raise Refuse(f"unknown role {role!r}")
        msg = d.get("message")
        if not isinstance(msg, dict) or "content" not in msg:
            raise Refuse("a turn with no message content")
        when = None
        if d.get("timestamp") is not None:
            try:
                when = parse_time(d["timestamp"])
            except ValueError as e:
                raise Refuse(f"no readable time in 'timestamp' ({e})")
        if d.get("isSidechain") is True:
            yield other(n, "cursor:sidechain")
            return
        content = msg["content"]
        if role == "user":
            for x in text_blocks(content):
                m = WRAP.match(x)
                x = m.group(1) if m else x
                if x.strip():
                    yield make(n, when, "user", x)
            if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
                yield other(n, "cursor:tool_result")
        else:
            for b in content if isinstance(content, list) else text_blocks(content):
                if isinstance(b, str):
                    b = {"type": "text", "text": b}
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text" and isinstance(b.get("text"), str) and b["text"].strip():
                    yield make(n, when, "agent", b["text"])
                elif b.get("type") == "tool_use":
                    name, args = b.get("name"), b.get("input") if isinstance(b.get("input"), dict) else {}
                    if not isinstance(name, str):
                        raise Refuse("a tool_use with no name")
                    if name in SHELL:
                        yield make(n, when, "tool", name="shell", args={"command": args.get("command", "") if isinstance(args.get("command", ""), str) else ""})
                    elif name in HELPER:
                        yield make(n, when, "tool", name="helper", args={"description": args.get("description", ""), "prompt": args.get("prompt", "")})
                    else:
                        yield make(n, when, "tool", name=name, args=args)
                else:
                    yield other(n, f"cursor:{b.get('type')}")
