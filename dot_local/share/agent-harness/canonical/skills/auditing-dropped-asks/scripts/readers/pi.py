"""Pi session records, version 3: a `session` header, then entries with `type`, `id`, `parentId` and an ISO `timestamp`.

Every entry is read in file order, so text on a branch the owner abandoned is kept.
"""
from .shape import Reader, Refuse, make, other, required_time, text_blocks

KNOWN = {"model_change", "thinking_level_change", "usage", "compaction", "context_edit", "branch_summary", "custom", "custom_message", "label", "session_info"}


def tool_args(name, args):
    if name == "bash":
        return "shell", {"command": args.get("command", "") if isinstance(args.get("command", ""), str) else ""}
    if name == "subagent":
        return "helper", {"description": str(args.get("agent", "")), "prompt": str(args.get("task", ""))}
    return name, args


class Pi(Reader):
    kind = "pi"
    source = "Pi session-format documentation, session version 3"

    def claims(self, objs):
        if objs and objs[0].get("type") == "session" and "version" in objs[0]:
            return True
        return any(o.get("type") == "message" and "parentId" in o and isinstance(o.get("message"), dict) for o in objs)

    def tool(self, n, when, name, args):
        name, args = tool_args(name, args)
        return make(n, when, "tool", name=name, args=args)

    def entries(self, n, d):
        kind = d.get("type")
        if kind == "session":
            if not isinstance(d.get("version"), int):
                raise Refuse("a session header with no integer version")
            yield other(n, "pi:session")
        elif kind in KNOWN:
            yield other(n, f"pi:{kind}")
        elif kind == "message":
            msg = d.get("message")
            if not isinstance(msg, dict):
                raise Refuse("a message entry with no message object")
            role = msg.get("role")
            if role not in ("user", "assistant", "toolResult", "system", "custom", "bashExecution", "branchSummary", "compactionSummary"):
                raise Refuse(f"unknown message role {role!r}")
            if role not in ("user", "assistant"):
                yield other(n, f"pi:{role}")
                return
            when = required_time(d)
            content = msg.get("content")
            blocks = content if isinstance(content, list) else []
            if role == "user":
                for x in text_blocks(content):
                    if x.strip():
                        yield make(n, when, "user", x)
                for b in blocks:
                    if isinstance(b, dict) and b.get("type") != "text":
                        yield other(n, f"pi:{b.get('type')}")
            elif isinstance(content, str):
                if content.strip():
                    yield make(n, when, "agent", content)
            else:
                for b in blocks:
                    if isinstance(b, str):
                        b = {"type": "text", "text": b}
                    if not isinstance(b, dict):
                        raise Refuse("a content block that is not an object or a string")
                    if b.get("type") == "text":
                        if not isinstance(b.get("text"), str):
                            raise Refuse("a text block with no string `text`")
                        if b["text"].strip():
                            yield make(n, when, "agent", b["text"])
                    elif b.get("type") == "toolCall":
                        name = b.get("name")
                        args = b.get("arguments") if isinstance(b.get("arguments"), dict) else {}
                        if not isinstance(name, str):
                            raise Refuse("a toolCall with no name")
                        yield self.tool(n, when, name, args)
                    elif b.get("type") != "text":
                        yield other(n, f"pi:{b.get('type')}")
        else:
            raise Refuse(f"unknown entry type {kind!r}")
