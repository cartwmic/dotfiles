"""Under the personal profile's scout seat file, the installed Claude Code runs t3_submit_output and none of the stand-in T3 server's other tools.

The seat file blocks the other T3 tools with a PreToolUse hook whose matcher leaves that one tool out (.chezmoitemplates/fleet_seat). Claude Code reads the matcher,
and one it cannot read blocks nothing, so this test asks the binary itself: a stand-in for the API calls four tools of a stand-in MCP server named t3-code, from the
session and from a helper it starts, and the server's own record says which calls arrived. A hook that times out blocks nothing either unless it says so
(onFailure), so one case stalls the hook's command. The binary runs in a throwaway HOME with no network and no key.
It skips when no claude binary is found (CI has none): run it after a Claude Code update. CLAUDE_BINARY names one explicitly.
"""
import copy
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
        events.append({"type": "content_block_start", "index": i, "content_block": dict(block, input={}) if "input" in block else dict(block, text="")})
        delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])} if "input" in block else {"type": "text_delta", "text": block["text"]}
        events.append({"type": "content_block_delta", "index": i, "delta": delta})
        events.append({"type": "content_block_stop", "index": i})
    events += [{"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 1}}, {"type": "message_stop"}]
    return "".join("event: %s\ndata: %s\n\n" % (e["type"], json.dumps(e)) for e in events).encode()


class Api(http.server.BaseHTTPRequestHandler):
    """Has whoever asks call every tool once. With `through_helper`, the session starts a helper and only the helper calls them."""

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        messages = json.dumps(body.get("messages", []))
        for message in body.get("messages", []):
            for block in message["content"] if isinstance(message["content"], list) else ():
                if block["type"] == "tool_result":
                    self.server.failed[block["tool_use_id"]] = bool(block.get("is_error"))
        blocks = [{"type": "text", "text": "done"}]
        if body.get("tools") and '"tool_result"' not in messages:
            if self.server.through_helper and HELPER_TASK not in messages:
                blocks = [{"type": "tool_use", "id": "helper", "name": "Agent",
                           "input": {"description": "t3 calls", "prompt": HELPER_TASK, "subagent_type": "general-purpose", "run_in_background": False}}]
            else:
                blocks = [{"type": "tool_use", "id": name, "name": "mcp__t3-code__" + name, "input": {}} for name in TOOLS]
        out = reply(blocks)
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("content-length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *args):
        pass


class ScoutT3ToolsBinaryTest(unittest.TestCase):
    def setUp(self):
        self.binary = find_binary()
        if self.binary is None:
            self.skipTest("no claude binary found (set CLAUDE_BINARY to check one)")
        env = fleet_env("personal")
        try:
            self.seat = json.loads(env.render("dot_claude/fleet/seat-scout.json.tmpl"))
        finally:
            env.close()

    def check(self, settings, blocked, through_helper=False, stalled=False):
        """One session with full access under SETTINGS finishes, the server gets every call but the BLOCKED ones, and the model is told those failed.

        The hook's command, agent-refuse, is missing, or when STALLED never returns: it reads a pipe nobody writes to."""
        api = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Api)
        api.through_helper, api.failed = through_helper, {}
        threading.Thread(target=api.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                record = home / "calls"
                record.touch()
                if stalled:
                    os.mkfifo(home / "silent")
                    command = home / ".local/bin/agent-refuse"
                    command.parent.mkdir(parents=True)
                    command.write_text('#!/bin/sh\nexec cat "$HOME/silent"\n')
                    command.chmod(0o755)
                (home / "seat.json").write_text(json.dumps(settings))
                (home / "mcp.json").write_text(json.dumps({"mcpServers": {"t3-code": {"command": sys.executable, "args": ["-c", SERVER, str(record), *TOOLS]}}}))
                env = {"PATH": os.environ["PATH"], "HOME": str(home), "ANTHROPIC_BASE_URL": "http://127.0.0.1:%d" % api.server_address[1], "ANTHROPIC_API_KEY": "x",
                       "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
                done = subprocess.run([str(self.binary), "-p", "--model", "claude-haiku-5-5", "--dangerously-skip-permissions", "--strict-mcp-config", "--mcp-config", str(home / "mcp.json"),
                                       "--settings", str(home / "seat.json")], input="hi", env=env, capture_output=True, text=True, timeout=60, cwd=tmp)
                ran = record.read_text().split()
        finally:
            api.shutdown()
            api.server_close()
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "done"), done.stderr)
        self.assertEqual(sorted(ran), sorted(set(TOOLS) - set(blocked)), "Claude Code %s" % self.binary)
        self.assertEqual(api.failed, {**{name: name in blocked for name in TOOLS}, **({"helper": False} if through_helper else {})})

    def test_only_the_result_tool_reaches_t3_from_a_scout_or_its_helper(self):
        unguarded = {k: v for k, v in self.seat.items() if k != "hooks"}
        for through_helper in (False, True):
            with self.subTest(through_helper=through_helper):
                self.check(unguarded, (), through_helper)   # all four arrive, so what is missing below was blocked by the hook
                self.check(self.seat, TOOLS[1:], through_helper)

    def test_a_hook_that_times_out_still_blocks(self):
        seat = copy.deepcopy(self.seat)
        (guard,) = seat["hooks"]["PreToolUse"]
        (hook,) = guard["hooks"]
        hook["timeout"] = 1
        self.check(seat, TOOLS[1:], stalled=True)
        del hook["onFailure"]
        self.check(seat, (), stalled=True)   # what Claude Code does by default: the calls go ahead


if __name__ == "__main__":
    unittest.main()
