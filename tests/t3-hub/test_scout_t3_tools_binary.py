"""Under the rendered scout seat file, the installed Claude Code runs t3_submit_output and no other tool of the T3 server.

The seat file blocks the other T3 tools with a PreToolUse hook whose matcher leaves that one tool out (.chezmoitemplates/fleet_seat). Claude Code reads the matcher,
and one it cannot read blocks nothing, so this test asks the binary itself: a stand-in for the API calls four tools of a stand-in MCP server named t3-code, from the
session and from a helper it starts, and the server's own record says which calls arrived. The binary runs in a throwaway HOME with no network and no key.
It skips when no claude binary is found (CI has none): run it after a Claude Code update. CLAUDE_BINARY names one explicitly.
"""
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from test_fizzy_grove_binary import find_binary
from test_t3_hub import fleet_env

TOOLS = ("t3_submit_output", "t3_submit_output_v2", "t3_thread_send", "a_tool_t3_adds_later")
SERVER = '''
import json, sys
for line in sys.stdin:
    call = json.loads(line)
    if "id" not in call:
        continue
    result = {}
    if call["method"] == "initialize":
        result = {"protocolVersion": call["params"]["protocolVersion"], "capabilities": {"tools": {}}, "serverInfo": {"name": "t3-code", "version": "1"}}
    elif call["method"] == "tools/list":
        result = {"tools": [{"name": n, "description": n, "inputSchema": {"type": "object"}} for n in sys.argv[2:]]}
    elif call["method"] == "tools/call":
        with open(sys.argv[1], "a") as record:
            record.write(call["params"]["name"] + "\\n")
        result = {"content": [{"type": "text", "text": "ran"}]}
    print(json.dumps({"jsonrpc": "2.0", "id": call["id"], "result": result}), flush=True)
'''
HELPER_TASK = "call every tool of the T3 server"


def reply(blocks):
    """BLOCKS as the event stream of one answer."""
    stop = "tool_use" if blocks[0]["type"] == "tool_use" else "end_turn"
    events = [{"type": "message_start", "message": {"id": "m", "type": "message", "role": "assistant", "model": "x", "content": [], "stop_reason": None,
                                                    "usage": {"input_tokens": 1, "output_tokens": 1}}}]
    for i, block in enumerate(blocks):
        events.append({"type": "content_block_start", "index": i, "content_block": dict(block, input={}) if "input" in block else block})
        if "input" in block:
            events.append({"type": "content_block_delta", "index": i, "delta": {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}})
        events.append({"type": "content_block_stop", "index": i})
    events += [{"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 1}}, {"type": "message_stop"}]
    return "".join("event: %s\ndata: %s\n\n" % (e["type"], json.dumps(e)) for e in events).encode()


class Api(http.server.BaseHTTPRequestHandler):
    """Has whoever asks call every tool once. With `through_helper`, the session starts a helper and only the helper calls them."""

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        messages = json.dumps(body.get("messages", []))
        blocks = [{"type": "text", "text": "done"}]
        if body.get("tools") and '"tool_result"' not in messages:
            if self.server.through_helper and HELPER_TASK not in messages:
                blocks = [{"type": "tool_use", "id": "helper", "name": "Agent",
                           "input": {"description": "t3 calls", "prompt": HELPER_TASK, "subagent_type": "general-purpose", "run_in_background": False}}]
            else:
                blocks = [{"type": "tool_use", "id": "call%d" % i, "name": "mcp__t3-code__" + name, "input": {}} for i, name in enumerate(TOOLS)]
        self.server.seen.append(messages)
        out = reply(blocks)
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("content-length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *args):
        pass


def calls_that_ran(binary, settings, through_helper):
    """The T3 tools that reached the server in one session under SETTINGS, and everything the session told the model."""
    api = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Api)
    api.through_helper, api.seen = through_helper, []
    threading.Thread(target=api.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            record = home / "calls"
            record.touch()
            (home / "seat.json").write_text(json.dumps(settings))
            (home / "mcp.json").write_text(json.dumps({"mcpServers": {"t3-code": {"command": sys.executable, "args": ["-c", SERVER, str(record), *TOOLS]}}}))
            env = {"PATH": os.environ["PATH"], "HOME": str(home), "ANTHROPIC_BASE_URL": "http://127.0.0.1:%d" % api.server_address[1], "ANTHROPIC_API_KEY": "x",
                   "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
            subprocess.run([str(binary), "-p", "--model", "claude-haiku-5-5", "--dangerously-skip-permissions", "--strict-mcp-config", "--mcp-config", str(home / "mcp.json"),
                            "--settings", str(home / "seat.json")], input="hi", env=env, capture_output=True, text=True, timeout=60, cwd=tmp)
            return record.read_text().split(), "\n".join(api.seen)
    finally:
        api.shutdown()
        api.server_close()


class ScoutT3ToolsBinaryTest(unittest.TestCase):
    def test_only_the_result_tool_reaches_t3_from_a_scout_or_its_helper(self):
        binary = find_binary()
        if binary is None:
            self.skipTest("no claude binary found (set CLAUDE_BINARY to check one)")
        env = fleet_env("personal")
        try:
            seat = json.loads(env.render("dot_claude/fleet/seat-scout.json.tmpl"))
        finally:
            env.close()
        unguarded = {k: v for k, v in seat.items() if k not in ("hooks", "permissions")}
        for through_helper in (False, True):
            with self.subTest(through_helper=through_helper):
                # without the hook all four arrive: the stand-ins work, so what is missing below was blocked
                ran, _ = calls_that_ran(binary, unguarded, through_helper)
                self.assertEqual(sorted(ran), sorted(TOOLS))
                ran, said = calls_that_ran(binary, seat, through_helper)
                self.assertEqual(ran, ["t3_submit_output"], "Claude Code %s" % binary)
                self.assertIn("PreToolUse:mcp__t3-code__t3_thread_send hook error", said)


if __name__ == "__main__":
    unittest.main()
