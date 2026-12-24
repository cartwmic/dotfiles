#!/usr/bin/env python3
"""Manual proof with the installed claude, codex and pi: each sends the key its settings do not hold.

The real apply script writes the settings into a scratch HOME (the fixture of test_mcp_key_header.py: a fake op, a made-up key). A local HTTP
server stands in for the documentation service and records the key header of every request. No model is called: `mcp list` for Claude Code and
Pi, and for Codex the app server's own `mcpServerStatus/list`, because `codex mcp list` does not connect.

    timeout 120 python3 tests/op-token/proof_mcp_key.py
Exit 0 when each program sent the key, and with a failing op Claude Code and Codex connected without one and Pi still started.
"""
import http.server
import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_mcp_key_header as fixture  # noqa: E402

PROGRAMS = {name: shutil.which(name) for name in ("claude", "codex", "pi")}
if shutil.which("mise"):  # a mise shim needs the real HOME, so find the program behind it first
    for name in ("claude", "codex"):
        r = subprocess.run(["mise", "which", name], capture_output=True, text=True)
        PROGRAMS[name] = r.stdout.strip() if r.returncode == 0 else PROGRAMS[name]


class Service(http.server.BaseHTTPRequestHandler):
    seen = []

    def log_message(self, *_args):
        pass

    def do_GET(self):
        self.send_response(405)
        self.end_headers()

    do_DELETE = do_GET

    def do_POST(self):
        message = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        self.seen.append(self.headers.get(fixture.HEADER))
        results = {"initialize": {"protocolVersion": (message.get("params") or {}).get("protocolVersion", "2025-06-18"), "capabilities": {"tools": {}},
                                  "serverInfo": {"name": "stand-in", "version": "1"}},
                   "tools/list": {"tools": [{"name": "lookup", "description": "x", "inputSchema": {"type": "object", "properties": {}}}]}}
        body = json.dumps({"jsonrpc": "2.0", "id": message.get("id"), "result": results.get(message.get("method"), {})}).encode()
        self.send_response(200 if "id" in message else 202)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body) if "id" in message else 0))
        self.end_headers()
        if "id" in message:
            self.wfile.write(body)


def codex_status(env, cwd):
    """Codex's list of MCP servers with their tools, from its app server: it connects to each and calls no model."""
    p = subprocess.Popen([PROGRAMS["codex"], "app-server"], env=env, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    try:  # stdin stays open: the app server stops when it closes, before it has answered
        for message in ({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "proof", "version": "1"}}}, {"method": "initialized"},
                        {"id": 2, "method": "mcpServerStatus/list", "params": {}}):
            p.stdin.write(json.dumps(message) + "\n")
            p.stdin.flush()
        return next((line for line in p.stdout if json.loads(line).get("id") == 2), "no answer")
    finally:
        p.kill()
        p.wait()


def main():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Service)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = "http://127.0.0.1:%d/mcp" % server.server_port
    failed = False
    case = fixture.McpKey()
    try:
        for state, want in (("op answers", fixture.KEY), ("op fails", None)):
            case.home_for()
            canonical = case.share / "canonical/mcp/servers.json"
            only = json.loads(canonical.read_text())["mcpServers"]["context7"]
            canonical.write_text(json.dumps({"mcpServers": {"context7": {**only, "url": url}}}))
            if state == "op fails":
                (case.home / "op-fails").touch()
            (case.home / "bin/claude").unlink()  # the real one registers the entry too
            case.env.update(CLAUDE_BIN=PROGRAMS["claude"], PI_CODING_AGENT_DIR=str(case.home / ".pi/agent"), PI_OFFLINE="1", PI_SKIP_VERSION_CHECK="1",
                            PI_TELEMETRY="0", DISABLE_AUTOUPDATER="1", CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1")
            case.env["PATH"] += os.pathsep + os.environ["PATH"]
            case.install("claude", "codex", "pi")
            work = case.home / "work"
            work.mkdir()
            for name in ("claude", "codex", "pi"):
                Service.seen.clear()
                if name == "codex":
                    out = codex_status(case.env, work)
                    connected = "lookup" in out
                else:
                    r = subprocess.run([PROGRAMS[name], "mcp", "list"], env=case.env, cwd=work, capture_output=True, text=True, timeout=60)
                    out = r.stdout + r.stderr
                    connected = "context7" in out and "onnected" in out and "ailed" not in out
                sent = sorted(set(map(str, Service.seen)))
                # Pi has no way to leave a header out: with no key it starts and marks this one server failed, without a request.
                ok = (not connected and not sent and "context7" in out) if name == "pi" and want is None else connected and sent == [str(want)]
                failed |= not ok
                print("%s  %-10s %-6s connected=%s, requests=%d, key header sent=%s" % ("PASS" if ok else "FAIL", state, name, connected, len(Service.seen), sent))
                if not ok:
                    print(out[-1500:])
            if case.holders() and state == "op fails" or any(not h.startswith(".cache/") for h in case.holders()):
                failed = True
                print("FAIL  the key is in", case.holders())
    finally:
        case.doCleanups()
        server.shutdown()
    return failed


if __name__ == "__main__":
    sys.exit(main())
