"""Claude Code session records: JSON lines of type user or assistant, each with a `message` and an ISO `timestamp`."""
import re

from .shape import Reader, Refuse, make, other, required_time, text_blocks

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
                    yield make(n, when, "user", x, marked=bool(d.get("origin")))
            for b in content if isinstance(content, list) else []:
                if isinstance(b, dict) and b.get("type") != "text":
                    yield other(n, f"claude:{b.get('type')}")
        elif isinstance(content, str):
            if content.strip():
                yield make(n, when, "agent", content)
        elif isinstance(content, list):
            for b in content:
                if isinstance(b, str):
                    b = {"type": "text", "text": b}
                if not isinstance(b, dict):
                    raise Refuse("a content block that is not an object or a string")
                if b.get("type") == "text":
                    if not isinstance(b.get("text"), str):
                        raise Refuse("a text block with no string `text`")
                    if b["text"].strip():
                        yield make(n, when, "agent", b["text"])
                elif b.get("type") == "tool_use":
                    name = b.get("name", "")
                    yield make(n, when, "tool", name=ALIASES.get(name, name), args=b.get("input") or {})
                elif b.get("type") != "text":
                    yield other(n, f"claude:{b.get('type')}")
