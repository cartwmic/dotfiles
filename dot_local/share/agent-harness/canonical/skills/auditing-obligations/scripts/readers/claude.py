"""Claude Code session records: JSON lines of type user or assistant, each with a `message` and an ISO `timestamp`."""
import re

from .shape import Reader, Refuse, make, other, required_time, blocks, text_blocks

NOTICE = re.compile(r"^\s*<(system-reminder|command-name|command-message|command-args|local-command-stdout|local-command-caveat)\b")
ALIASES = {"Bash": "shell", "Agent": "helper"}


class Claude(Reader):
    kind = "claude"
    source = "Claude Code 2.x records of this machine"

    def claims(self, objs):
        return any(o.get("type") in ("user", "assistant") and isinstance(o.get("message"), dict) and "content" in o["message"] for o in objs)

    def entries(self, n, d):
        kind = d.get("type")
        if not isinstance(kind, str):
            raise Refuse("a line with no type")
        if kind not in ("user", "assistant"):
            yield other(n, f"claude:{kind}")
            return
        msg = d.get("message")
        if not isinstance(msg, dict):
            raise Refuse(f"a {kind} entry with no message object")
        when = required_time(d)
        content = msg.get("content")
        if kind == "user":
            if d.get("isMeta") or d.get("isCompactSummary"):
                yield make(n, when, "injected")
                return
            for x in text_blocks(content):
                if not x.strip():
                    continue
                if NOTICE.match(x):
                    yield make(n, when, "injected")
                else:
                    origin = d.get("origin")
                    non_owner = bool(origin) and not (isinstance(origin, dict) and origin.get("kind") == "human")
                    yield make(n, when, "user", x, marked=non_owner)
            for b in blocks(content):
                if b.get("type") != "text":
                    yield other(n, f"claude:{b.get('type')}")
        else:
            for b in blocks(content):
                if b.get("type") == "text":
                    if b["text"].strip():
                        yield make(n, when, "agent", b["text"])
                elif b.get("type") == "tool_use":
                    name = b.get("name", "")
                    yield make(n, when, "tool", name=ALIASES.get(name, name), args=b.get("input") or {})
                else:
                    yield other(n, f"claude:{b.get('type')}")
