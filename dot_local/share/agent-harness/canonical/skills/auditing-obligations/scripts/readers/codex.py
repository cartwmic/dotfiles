"""Codex rollouts: `{"timestamp": <ISO>, "type": <kind>, "payload": {...}}` per line.

The owner's and the agent's words come from the `event_msg` lines only: the `response_item` lines repeat them with injected context, so reading both counts each twice.
`response_item` is read for tool calls.
"""
import json

from .shape import Reader, Refuse, command_text, make, other, required_time

TOP = {"session_meta", "response_item", "event_msg", "turn_context", "compacted", "inter_agent_communication", "token_usage_record", "world_state", "dynamic_tools_updated"}
SHELL = {"exec_command": "cmd", "shell_command": "command", "shell": "command", "container.exec": "command"}


def parse_args(raw):
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            value = json.loads(raw)
        except ValueError:
            return {"input": raw}
        return value if isinstance(value, dict) else {"input": raw}
    return {}


class Codex(Reader):
    kind = "codex"
    source = "openai/codex rollout source (history, protocol, rollout crates)"

    def claims(self, objs):
        return any(o.get("type") in TOP and isinstance(o.get("payload"), dict) and "timestamp" in o for o in objs)

    def entries(self, n, d):
        kind = d.get("type")
        if kind not in TOP:
            raise Refuse(f"unknown rollout line type {kind!r}")
        payload = d.get("payload")
        if not isinstance(payload, dict):
            raise Refuse(f"a {kind} line with no payload object")
        when = required_time(d)
        sub = payload.get("type")
        if kind == "event_msg" and sub in ("user_message", "agent_message"):
            message = payload.get("message")
            if not isinstance(message, str):
                raise Refuse(f"a {sub} with no text in `message`")
            if message.strip():
                yield make(n, when, "user" if sub == "user_message" else "agent", message)
        elif kind == "event_msg" and sub == "item_completed":
            item = payload.get("item")
            if not isinstance(item, dict):
                raise Refuse("an item_completed with no item object")
            item_type = item.get("type")
            if item_type in ("UserMessage", "AgentMessage"):
                content = item.get("content")
                if not isinstance(content, list):
                    raise Refuse(f"a {item_type} with no content list")
                parts = [part["text"] for part in content if isinstance(part, dict) and isinstance(part.get("text"), str) and part["text"].strip()]
                text = "\n".join(parts)
                if text.strip():
                    yield make(n, when, "user" if item_type == "UserMessage" else "agent", text)
            else:
                yield other(n, f"codex:{kind}/{sub}/{item_type}" if item_type else f"codex:{kind}/{sub}")
        elif kind == "response_item" and sub in ("function_call", "custom_tool_call", "local_shell_call"):
            yield self.tool(n, when, sub, payload)
        else:
            yield other(n, f"codex:{kind}/{sub}" if sub else f"codex:{kind}")

    def tool(self, n, when, sub, p):
        if sub == "local_shell_call":
            action = p.get("action") if isinstance(p.get("action"), dict) else {}
            return make(n, when, "tool", name="shell", args={"command": command_text(action.get("command"))})
        name = p.get("name")
        if not isinstance(name, str):
            raise Refuse(f"a {sub} with no tool name")
        args = parse_args(p.get("arguments") if sub == "function_call" else p.get("input"))
        if name in SHELL:
            return make(n, when, "tool", name="shell", args={"command": command_text(args.get(SHELL[name]))})
        if name == "spawn_agent":
            prompt = args.get("message") if isinstance(args.get("message"), str) else json.dumps(args)
            return make(n, when, "tool", name="helper", args={"description": args.get("agent_type", ""), "prompt": prompt})
        return make(n, when, "tool", name=name, args=args)
