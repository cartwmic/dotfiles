"""Antigravity `transcript.jsonl`: one step per line (`step_index`, `type`, `source`, `created_at`, `content`, `tool_calls`).

A repeated `step_index` keeps the last line and counts each replaced one. Only an ISO `created_at` is read.
"""
from .shape import Entry, Reader, Refuse, command_text, make, other, required_time

SOURCES = ("USER_EXPLICIT", "MODEL", "SYSTEM")
SHELL = {"run_command", "RUN_COMMAND"}
HELPER = {"invoke_subagent", "INVOKE_SUBAGENT"}


class Antigravity(Reader):
    kind = "antigravity"
    source = "volute issue 202 (Antigravity App 2.29, IDE 2.6, agy 1.5)"

    def claims(self, objs):
        return any("step_index" in o and "source" in o for o in objs)

    def read(self, path):
        parsed = list(self.parse(path))
        last = {}
        for n, obj in parsed:
            if not isinstance(obj, Entry) and isinstance(obj.get("step_index"), int):
                last[obj["step_index"]] = n
        for n, obj in parsed:
            if isinstance(obj, Entry):
                yield obj
            elif isinstance(obj.get("step_index"), int) and last[obj["step_index"]] != n:
                yield other(n, "antigravity:replaced by a later line of the same step_index")
            else:
                yield from self.guarded(n, obj)

    def entries(self, n, d):
        step, kind, source = d.get("step_index"), d.get("type"), d.get("source")
        if not isinstance(step, int) or not isinstance(kind, str):
            raise Refuse("a step with no integer step_index or no type")
        if source not in SOURCES:
            raise Refuse(f"unknown source {source!r}")
        calls = d.get("tool_calls")
        if calls is not None and not isinstance(calls, list):
            raise Refuse("tool_calls is not a list")
        when = required_time(d, "created_at")
        if not isinstance(d.get("created_at"), str):
            raise Refuse("created_at is not an ISO time string")
        content = d.get("content")
        if source == "SYSTEM":
            yield make(n, when, "injected")
        elif source == "USER_EXPLICIT":
            if not isinstance(content, str):
                raise Refuse("a user step with no text in `content`")
            if content.strip():
                yield make(n, when, "user", content)
        elif kind == "PLANNER_RESPONSE" and isinstance(content, str) and content.strip():
            yield make(n, when, "agent", content)
        elif not calls or (isinstance(content, str) and content.strip()):
            yield other(n, f"antigravity:{kind}")
        for c in calls or []:
            if not isinstance(c, dict) or not isinstance(c.get("name"), str):
                raise Refuse("a tool call with no name")
            args = c.get("args") if isinstance(c.get("args"), dict) else {}
            if c["name"] in SHELL:
                yield make(n, when, "tool", name="shell", args={"command": command_text(args.get("CommandLine", args.get("command")))})
            elif c["name"] in HELPER:
                yield make(n, when, "tool", name="helper", args={"description": "", "prompt": "\n".join(str(v) for v in args.values() if isinstance(v, str))})
            else:
                yield make(n, when, "tool", name=c["name"], args=args)
