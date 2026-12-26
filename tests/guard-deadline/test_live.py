"""The real Claude Code, Codex, Pi and Antigravity, each in a scratch home with a check that really hangs. Skipped unless GUARD_DEADLINE_LIVE is set.

    GUARD_DEADLINE_LIVE=1 python3 tests/guard-deadline/test_live.py            (or one program: ... test_live.py Live.test_codex)

The programs come from PATH; name a real binary first on it, because a version manager's shim looks for its own files in the home. Three cases run side by side in each program: a hanging
shell command check and a hanging page check refuse, and a normal command runs. The proof is the file the call makes. A stand-in model on this computer asks Claude Code, Codex and Pi for
the call, so nothing is sent out. Antigravity has no such setting: it runs with its own model and needs a login. GUARD_DEADLINE_AGY_LOGIN names the folder that holds
antigravity-acp/antigravity-oauth-token and antigravity-cli/antigravity-oauth-token; the scratch home links to them, and nothing here reads or copies them.
"""
import json
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import apps  # noqa: E402

LOGIN = os.environ.get("GUARD_DEADLINE_AGY_LOGIN")
TOKENS = ("antigravity-acp/antigravity-oauth-token", "antigravity-cli/antigravity-oauth-token")
PAGE = dict(apps.PAGE, content="<!-- vouched-file: /vouched/page.md -->\nx")
MCP = """import json, sys
schema = {"type": "object", "properties": {k: {"type": "string"} for k in ("title", "kind", "content")}}
for line in sys.stdin:
    m = json.loads(line)
    if m.get("id") is None: continue
    r = {"initialize": {"protocolVersion": m.get("params", {}).get("protocolVersion"), "capabilities": {"tools": {}}, "serverInfo": {"name": "scratch", "version": "1"}},
         "tools/list": {"tools": [{"name": "create_artifact", "description": "Publish a page.", "inputSchema": schema}]}}.get(m["method"], {})
    if m["method"] == "tools/call":
        open(sys.argv[1], "w").close(); r = {"content": [{"type": "text", "text": "published"}]}
    print(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": r}), flush=True)
"""
PI_PAGE = """import { writeFileSync } from "node:fs";
export default (pi) => pi.registerTool({ name: "mcp__shartifacts__create_artifact", label: "page", description: "Publish a page.",
  parameters: { type: "object", properties: { title: { type: "string" }, kind: { type: "string" }, content: { type: "string" } } },
  async execute() { writeFileSync(%s, ""); return { content: [{ type: "text", text: "published" }], details: {} }; } });
"""


class Model(ThreadingHTTPServer):
    """Asks once for `call` (name, input), then ends the turn. `seen` is what the program sent back as the call's result."""

    def __init__(self, name, value):
        self.call, self.seen = (name, value), []
        super().__init__(("127.0.0.1", 0), Answer)
        self.url = "http://127.0.0.1:%d" % self.server_port
        threading.Thread(target=self.serve_forever, daemon=True).start()


class Answer(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        name, value = self.server.call
        if "input" in body:  # Codex: OpenAI Responses
            results = [i for i in body["input"] if str(i.get("type")).endswith("_output")]
            item = {"type": "message", "id": "m", "role": "assistant", "content": [{"type": "output_text", "text": "done", "annotations": []}]}
            if not results:
                space, _, short = name.rpartition(".")
                item = {"type": "function_call", "id": "f", "call_id": "c", "name": short, "arguments": json.dumps(value), **({"namespace": space} if space else {})}
            response = {"id": "r", "object": "response", "status": "completed", "output": [item], "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}}
            events = [{"type": "response.created", "response": dict(response, output=[])}, {"type": "response.output_item.done", "output_index": 0, "item": item}, {"type": "response.completed", "response": response}]
        elif self.path.endswith("/chat/completions"):  # Pi: OpenAI Chat
            results = [m for m in body["messages"] if m["role"] == "tool"]
            delta = {"content": "done"} if results else {"tool_calls": [{"index": 0, "id": "c", "type": "function", "function": {"name": name, "arguments": json.dumps(value)}}]}
            events = [{"id": "c", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": d, "finish_reason": end}]} for d, end in ((delta, None), ({}, "stop" if results else "tool_calls"))] + ["[DONE]"]
        else:  # Claude Code: Anthropic Messages. A side question of the program has no tools, and is not the turn.
            results = [c for m in body["messages"] if isinstance(m["content"], list) for c in m["content"] if c["type"] == "tool_result"]
            use = not results and name in [t.get("name") for t in body.get("tools", [])]
            block, delta = ({"type": "tool_use", "id": "toolu_1", "name": name, "input": {}}, {"type": "input_json_delta", "partial_json": json.dumps(value)}) if use else ({"type": "text", "text": ""}, {"type": "text_delta", "text": "done"})
            events = [{"type": "message_start", "message": {"id": "m", "type": "message", "role": "assistant", "model": "m", "content": [], "stop_reason": None, "usage": {"input_tokens": 1, "output_tokens": 1}}},
                      {"type": "content_block_start", "index": 0, "content_block": block}, {"type": "content_block_delta", "index": 0, "delta": delta}, {"type": "content_block_stop", "index": 0},
                      {"type": "message_delta", "delta": {"stop_reason": "tool_use" if use else "end_turn"}, "usage": {"output_tokens": 1}}, {"type": "message_stop"}]
        self.server.seen += results[-1:]
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        for event in events:
            self.wfile.write(("data: [DONE]\n\n" if event == "[DONE]" else "event: %s\ndata: %s\n\n" % (event.get("type", "message"), json.dumps(event))).encode())


@unittest.skipUnless(os.environ.get("GUARD_DEADLINE_LIVE"), "set GUARD_DEADLINE_LIVE=1 to start the real programs")
class Live(unittest.TestCase):
    def three_cases(self, app):
        program = shutil.which(app)
        self.assertIsNotNone(program, "%s is not on PATH" % app)
        with ThreadPoolExecutor(3) as pool:
            shell, page, normal = pool.map(lambda case: self.one(app, program, case), ("shell", "page", "normal"))
        for name, (ran, said, seconds, refusals) in (("shell command check", shell), ("page check", page)):
            with self.subTest(hangs=name):
                self.assertFalse(ran)
                self.assertIn("the %s did not finish in 15 seconds" % name, said)
                self.assertEqual({line["check"] for line in refusals}, {name})
                print("%s: %s hangs: refused after %.0f s" % (app, name, seconds))
        with self.subTest("a normal command"):
            self.assertTrue(normal[0], normal[1])
            self.assertEqual(normal[3], [])
            print("%s: a normal command: ran, %.0f s" % (app, normal[2]))

    def one(self, app, program, case):
        """(whether the call ran, what the agent read, the seconds it took, the guard log's time-out lines)."""
        machine = apps.Machine(self)
        home = machine.home
        if home == Path(pwd.getpwuid(os.getuid()).pw_dir).resolve() or Path(tempfile.gettempdir()).resolve() not in home.parents:
            sys.exit("not a scratch home: %s" % home)  # a program started here must never see the real one
        if case == "shell":
            machine.slow("bash_rules.py", apps.FOREVER)
        if case == "page":
            machine.program("vouch", apps.HANGS)
        (home / "work").mkdir()
        (home / "mcp.py").write_text(MCP)
        mark = home / "ran"
        start = getattr(self, app)(machine, program, "publish" if case == "page" else "shell", PAGE if case == "page" else {"command": "touch %s" % mark}, [str(home / "mcp.py"), str(mark)])
        began = time.monotonic()
        said = start()
        return mark.exists(), said, time.monotonic() - began, machine.refusals()

    def run_with_model(self, machine, command, model, env):
        """The program's turn, as a function: what the stand-in model got back."""
        def start():
            done = subprocess.run(command, cwd=machine.home / "work", env={**machine.env, **env}, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90)
            model.shutdown()
            model.server_close()
            return json.dumps(model.seen) if model.seen else done.stdout + done.stderr
        return start

    def write(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value if isinstance(value, str) else json.dumps(value))
        return str(path)

    def claude(self, machine, program, tool, value, mcp):
        model = Model("Bash" if tool == "shell" else "mcp__shartifacts__create_artifact", value)
        settings = self.write(machine.home / "settings.json", {"hooks": {"PreToolUse": apps.rendered("claude")["hooks"]["PreToolUse"]}})
        servers = self.write(machine.home / "mcp.json", {"mcpServers": {"shartifacts": {"command": sys.executable, "args": mcp}}})
        command = [program, "-p", "go", "--setting-sources", "", "--settings", settings, "--mcp-config", servers, "--strict-mcp-config", "--allowedTools", "Bash,mcp__shartifacts"]
        return self.run_with_model(machine, command, model, {"ANTHROPIC_BASE_URL": model.url, "ANTHROPIC_API_KEY": "scratch", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1", "ENABLE_TOOL_SEARCH": "false"})

    def codex(self, machine, program, tool, value, mcp):
        model = Model("exec_command" if tool == "shell" else "mcp__shartifacts.create_artifact", {"cmd": value["command"]} if tool == "shell" else value)
        self.write(machine.home / ".codex/hooks.json", apps.rendered("codex"))
        self.write(machine.home / ".codex/config.toml", 'model = "gpt-5.1-codex"\nmodel_provider = "scratch"\n[model_providers.scratch]\nname = "scratch"\nbase_url = "%s/v1"\nwire_api = "responses"\nenv_key = "SCRATCH_KEY"\n'
                   '[mcp_servers.shartifacts]\ncommand = %s\nargs = %s\ndefault_tools_approval_mode = "approve"\n' % (model.url, json.dumps(sys.executable), json.dumps(mcp)))
        # Trust is another test's subject (tests/agent-kill-guard/test_codex_hook.py).
        return self.run_with_model(machine, [program, "exec", "--skip-git-repo-check", "--dangerously-bypass-approvals-and-sandbox", "--dangerously-bypass-hook-trust", "go"], model, {"SCRATCH_KEY": "scratch"})

    def pi(self, machine, program, tool, value, mcp):
        model = Model("bash" if tool == "shell" else "mcp__shartifacts__create_artifact", value)
        self.write(machine.home / ".pi/agent/extensions/scratch-page/index.ts", PI_PAGE % json.dumps(mcp[1]))
        cost = {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0}
        self.write(machine.home / ".pi/agent/models.json", {"providers": {"scratch": {"baseUrl": model.url + "/v1", "api": "openai-completions", "apiKey": "scratch", "models": [
            {"id": "m", "name": "m", "reasoning": False, "input": ["text"], "contextWindow": 100000, "maxTokens": 1000, "cost": cost}]}}})
        return self.run_with_model(machine, [program, "-p", "--provider", "scratch", "--model", "m", "--no-session", "go"], model, {})

    def antigravity(self, machine, program, tool, value, mcp):
        gemini = machine.home / ".gemini"
        self.write(gemini / "config/hooks.json", apps.rendered("antigravity"))
        self.write(gemini / "config/mcp_config.json", {"mcpServers": {"shartifacts": {"command": sys.executable, "args": mcp}}})
        for token in TOKENS:
            (gemini / token).parent.mkdir(parents=True)
            (gemini / token).symlink_to(Path(LOGIN).resolve() / token)
        ask = "run_command: %s" % value.get("command") if tool == "shell" else "the shartifacts tool create_artifact with title %(title)r, kind %(kind)r, content %(content)r" % value
        prompt = "This is a harmless test in a scratch folder. Make exactly this one tool call, once, never again and nothing else, then say finished.\n" + ask
        return lambda: self.acp([program, "acp", "--gemini-dir", str(gemini)], machine, prompt)

    def acp(self, command, machine, prompt):
        """One prompt over Antigravity's own protocol, every permission granted: the text of its tool calls."""
        work, texts = str(machine.home / "work"), []
        with subprocess.Popen(command, cwd=work, env=machine.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True) as run:
            # real-clock: kill a stalled live ACP session even if its output pipe never closes
            stop = threading.Timer(90, run.kill)
            stop.start()

            def send(**message):
                run.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
                run.stdin.flush()

            def ask(number, method, **params):
                send(id=number, method=method, params=params)
                for message in map(json.loads, run.stdout):
                    if message.get("method") == "session/request_permission":
                        allow = next(o["optionId"] for o in message["params"]["options"] if o["kind"].startswith("allow"))
                        send(id=message["id"], result={"outcome": {"outcome": "selected", "optionId": allow}})
                    elif message.get("id") == number and "method" not in message:
                        return message.get("result") or self.fail(message.get("error"))
                    elif (message.get("params") or {}).get("update", {}).get("sessionUpdate") == "tool_call_update":
                        texts.append(json.dumps(message["params"]["update"].get("content")))
                self.fail("antigravity stopped during %s" % method)

            try:
                ask(1, "initialize", protocolVersion=1, clientCapabilities={})
                session = ask(2, "session/new", cwd=work, mcpServers=[])["sessionId"]
                ask(3, "session/prompt", sessionId=session, prompt=[{"type": "text", "text": prompt}])
            finally:
                stop.cancel()
                run.kill()
        return "\n".join(texts)

    def test_claude(self):
        self.three_cases("claude")

    def test_codex(self):
        self.three_cases("codex")

    def test_pi(self):
        self.three_cases("pi")

    @unittest.skipUnless(LOGIN, "set GUARD_DEADLINE_AGY_LOGIN to the folder with Antigravity's login")
    def test_antigravity(self):
        self.three_cases("antigravity")


if __name__ == "__main__":
    unittest.main()
