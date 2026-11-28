"""Pi session records: `~/.pi/agent/sessions/--<project path>--/<time>_<session id>.jsonl`. Line one is a header
`{"type":"session","version":3,"id":...,"timestamp":<ISO>,"cwd":...}`; every other line is an entry with `type`, `id`, `parentId` and an ISO `timestamp`.

Format taken from Pi's own documentation (packages/coding-agent/docs/session-format.md and message-types.md in badlogic/pi-mono, now
earendil-works/pi), session version 3 (version 1 and 2 files are migrated by Pi on load; this reader reads their message entries the same way).
Never run against a real session here.

Entries form a tree by `parentId`, so a file may hold branches the owner abandoned. Every entry is read in file order, so no text is lost; the cut does not
tell the branches apart. Tool results, system messages, compaction and branch summaries, extension messages and bookkeeping entries are left out and counted.
"""
from .shape import Reader, Refuse, make, other, required_time, text_blocks

KNOWN = {"model_change", "thinking_level_change", "usage", "compaction", "context_edit", "branch_summary", "custom", "custom_message", "label", "session_info"}


def tool_args(name, args):
    if name == "bash":
        return "shell", {"command": args.get("command", "") if isinstance(args.get("command", ""), str) else ""}
    if name == "subagent":  # the subagent extension of Pi's examples: {agent, task}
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
            if role == "user":
                for x in text_blocks(content):
                    if x.strip():
                        yield make(n, when, "user", x)
            else:
                for b in content if isinstance(content, list) else []:
                    if not isinstance(b, dict):
                        continue
                    if b.get("type") == "text" and isinstance(b.get("text"), str) and b["text"].strip():
                        yield make(n, when, "agent", b["text"])
                    elif b.get("type") == "toolCall":
                        name = b.get("name")
                        args = b.get("arguments") if isinstance(b.get("arguments"), dict) else {}
                        if not isinstance(name, str):
                            raise Refuse("a toolCall with no name")
                        yield self.tool(n, when, name, args)
        else:
            raise Refuse(f"unknown entry type {kind!r}")
