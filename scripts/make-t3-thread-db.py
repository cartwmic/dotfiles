#!/usr/bin/env python3
"""Make tests/t3-workflows/fixtures/t3-made.sqlite.gz: a database that T3 itself wrote, for the tests of the watchdog's "is this thread working?" read.

A scratch T3 server runs five threads with the real `claude` program, which talks to a stand-in model in this process. Nothing is read from this user's T3, and no real model is called.
  made-done             its run is over
  made-running          its run is still in a command
  made-background       its run is over, and a command it started still runs in the background
  made-background-done  its run is over, and so is its background command
  made-second-session   it has two sessions: the old one is idle, and a command of the active one runs in the background
T3 is also asked to start a second session in made-background. It must refuse, because that would end the command. So background work is only ever in a thread's active session, and the watchdog reads only that one.
The server's sign-in rows are left out of the file. The committed file was made with T3 0.1.18-nightly.20261221.6587. Make it again when T3 changes how it stores provider threads:

  python3 scripts/make-t3-thread-db.py T3_PROGRAM CLAUDE_PROGRAM [OUT.sqlite.gz]
"""
import http.server
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

FIXTURE = Path(__file__).resolve().parents[1] / "tests/t3-workflows/fixtures/t3-made.sqlite.gz"
# The one command the stand-in model asks for in each thread.
COMMANDS = {
    "done": None,
    "running": {"command": "sleep 900", "timeout": 600000, "description": "wait"},
    "background": {"command": "sleep 900", "run_in_background": True, "description": "wait"},
    "background-done": {"command": "sleep 2", "run_in_background": True, "description": "wait"},
    "second-session": {"command": "sleep 900", "run_in_background": True, "description": "wait"},
}
STATE_SQL = """
SELECT t.thread_id, (SELECT group_concat(status) FROM orchestration_v2_projection_runs r WHERE r.thread_id = t.thread_id),
  (SELECT json_array_length(payload_json, '$.pendingBackgroundTasks') FROM orchestration_v2_projection_provider_threads w
   WHERE w.provider_thread_id = json_extract(t.payload_json, '$.activeProviderThreadId'))
FROM orchestration_v2_projection_threads t"""
DISPATCH_JS = """
const {token, payload, port} = JSON.parse(require('fs').readFileSync(0, 'utf8'));
(async () => {
  const headers = {authorization: 'Bearer ' + token, 'x-t3-orchestration-protocol': '2'};
  const {ticket} = await (await fetch(`http://127.0.0.1:${port}/api/auth/websocket-ticket`, {method: 'POST', headers})).json();
  const ws = new WebSocket(`ws://127.0.0.1:${port}/ws?orchestrationProtocol=2&wsTicket=` + encodeURIComponent(ticket));
  ws.onopen = () => ws.send(JSON.stringify({_tag: 'Request', id: '1', tag: 'orchestration.dispatchCommand', payload, headers: []}));
  ws.onmessage = (event) => { console.log(event.data.slice(0, 900)); process.exit(JSON.parse(event.data).exit?._tag === 'Success' ? 0 : 1); };
})();
"""


class Model(http.server.BaseHTTPRequestHandler):
    """Asks for the thread's command once, then says "ok"."""
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))) or b"{}")
        text = json.dumps(body.get("messages", []))
        case = next((c for c in COMMANDS if f"scratch case {c}." in text), None)
        can_run = any(tool.get("name") == "Bash" for tool in body.get("tools", []))
        command = COMMANDS.get(case) if can_run and "tool_result" not in text else None
        if command:
            block = {"type": "tool_use", "id": "toolu_" + uuid.uuid4().hex[:20], "name": "Bash", "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(command)}
        else:
            block, delta = {"type": "text", "text": ""}, {"type": "text_delta", "text": "ok"}
        message = {"id": "msg_" + uuid.uuid4().hex[:20], "type": "message", "role": "assistant", "model": "stand-in", "content": [], "stop_reason": None,
                   "usage": {"input_tokens": 1, "output_tokens": 1}}
        events = [
            {"type": "message_start", "message": message},
            {"type": "content_block_start", "index": 0, "content_block": block},
            {"type": "content_block_delta", "index": 0, "delta": delta},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "tool_use" if command else "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 1}},
            {"type": "message_stop"},
        ]
        data = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events).encode()
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def until(what, check, seconds=60):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return
        time.sleep(0.3)
    raise SystemExit(f"timed out: {what}")


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def finished(db, thread):
    with sqlite3.connect(db, uri=True) as conn:
        return conn.execute("SELECT group_concat(status) FROM orchestration_v2_projection_runs WHERE thread_id = ?", (thread,)).fetchone()[0] == "completed"


def settled(db):
    with sqlite3.connect(db, uri=True) as conn:
        state = {thread: (runs, pending) for thread, runs, pending in conn.execute(STATE_SQL)}
    runs = {thread: set(str(states).split(",")) for thread, (states, _) in state.items()}
    pending = {thread: count for thread, (_, count) in state.items()}
    return (runs["made-done"] == runs["made-background"] == runs["made-background-done"] == runs["made-second-session"] == {"completed"} and runs["made-running"] == {"running"}
            and pending["made-background"] == pending["made-second-session"] == 1 and pending["made-background-done"] == 0)


def make(t3, claude, out, work):
    model = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Model)
    threading.Thread(target=model.serve_forever, daemon=True).start()
    home, node, port = work / "home", shutil.which("node"), free_port()
    base, project, programs = home / ".t3", home / "project", work / "bin"
    for folder in (base / "userdata", project, programs):
        folder.mkdir(parents=True)
    (base / "userdata/settings.json").write_text(json.dumps({"workflowsEnabled": True}))
    (programs / "claude").symlink_to(claude)
    env = {"HOME": str(home), "T3CODE_HOME": str(base), "PATH": f"{programs}:{Path(node).parent}:/usr/bin:/bin", "LANG": "C.UTF-8", "SHELL": "/bin/sh",
           "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{model.server_address[1]}", "ANTHROPIC_API_KEY": "x", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}

    def run(command, text=None):
        return subprocess.run(command, env=env, cwd=home, capture_output=True, text=True, timeout=60, input=text)

    def cli(*args, text=None):
        done = run([t3, *args, "--base-dir", str(base)], text)
        if done.returncode:
            raise SystemExit(f"t3 {' '.join(args[:2])} failed: {(done.stdout + done.stderr)[:600]}")
        return done.stdout

    with open(work / "server.log", "wb") as log:
        server = subprocess.Popen([t3, "serve", "--base-dir", str(base), "--no-browser", "--host", "127.0.0.1", "--port", str(port)],
                                  env=env, cwd=home, stdout=log, stderr=log, start_new_session=True)
    try:
        # A `t3` command that runs before the server is up starts a server of its own, so wait for the port first.
        until("the server's port", lambda: socket.socket().connect_ex(("127.0.0.1", port)) == 0)
        until("the server", lambda: run([t3, "workflow", "list", "--json", "--base-dir", str(base)]).returncode == 0)
        project_id = re.search(r"Added project (\S+)", cli("project", "add", str(project), "--title", "scratch")).group(1)
        token = cli("auth", "session", "issue", "--ttl", "5m", "--scope", "orchestration:read", "--scope", "orchestration:operate", "--token-only").strip()

        def dispatch(kind, case, **fields):
            payload = {"type": kind, "createdBy": "agent", "creationSource": "mcp", "commandId": str(uuid.uuid4()), "threadId": f"made-{case}", **fields}
            return run([node, "-e", DISPATCH_JS], json.dumps({"token": token, "payload": payload, "port": port}))

        def second_session(case):
            return dispatch("message.dispatch", case, messageId=str(uuid.uuid4()), text=f"scratch case {case}.", attachments=[], freshContext=True, dispatchMode={"type": "start_immediately"})

        for case in COMMANDS:
            done = dispatch("thread.create", case, projectId=project_id, title=case, modelSelection={"instanceId": "claudeAgent", "model": "claude-haiku-5-5"},
                            runtimeMode="full-access", interactionMode="default", branch=None, worktreePath=None)
            if done.returncode:
                raise SystemExit(f"could not make thread {case}: {done.stdout}{done.stderr}")
        for case in COMMANDS:
            cli("thread", "send", f"made-{case}", "-", text="hello" if case == "second-session" else f"scratch case {case}.")
        db = f"file:{base / 'userdata/statev2.sqlite'}?mode=ro"
        until("the first session", lambda: finished(db, "made-second-session"))
        done = second_session("second-session")
        if done.returncode:
            raise SystemExit(f"no second session: {done.stdout}{done.stderr}")
        until("the five threads", lambda: settled(db))
        refused = second_session("background")
        if "a fresh session would end them" not in refused.stdout:
            raise SystemExit(f"T3 no longer refuses a second session while a command runs in the background: {refused.stdout}{refused.stderr}")
        copy = work / "made.sqlite"
        with sqlite3.connect(db, uri=True) as conn:
            conn.execute("VACUUM INTO ?", (str(copy),))
    finally:
        os.killpg(server.pid, signal.SIGTERM)
        try:
            server.wait(15)
        except subprocess.TimeoutExpired:
            os.killpg(server.pid, signal.SIGKILL)
    with sqlite3.connect(copy) as conn:
        conn.execute("DELETE FROM auth_sessions")
        conn.execute("DELETE FROM auth_pairing_links")
    with sqlite3.connect(copy, isolation_level=None) as conn:
        conn.execute("VACUUM")
    out.write_bytes(subprocess.run(["gzip", "-9nc", str(copy)], check=True, capture_output=True).stdout)


if __name__ == "__main__":
    if len(sys.argv) not in (3, 4):
        raise SystemExit(__doc__)
    target = Path(sys.argv[3]) if len(sys.argv) == 4 else FIXTURE
    with tempfile.TemporaryDirectory(prefix="t3-made-", dir="/tmp", ignore_cleanup_errors=True) as scratch:
        make(sys.argv[1], os.path.realpath(sys.argv[2]), target.resolve(), Path(scratch))
    print(f"{target}: {target.stat().st_size} bytes")
