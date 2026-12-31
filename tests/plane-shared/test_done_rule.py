#!/usr/bin/env python3
"""The Plane tools finish no item, in the private copy and in the shared one: the real Plane program at the version plane-mcp pins (fetched with uvx as plane-mcp does, or with pip where there is no uvx), against a stand-in for Plane.

    python3 tests/plane-shared/test_done_rule.py -v
"""
import fcntl
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
import source_tree  # noqa: E402
VERSION = re.search(r"^PLANE_MCP_VERSION=(\S+)$", (REPO / "dot_local/bin/executable_plane-mcp").read_text(), re.M)[1]
PROJECT = "11111111-2222-3333-4444-555555555555"
GROUPS = {"s-done": "completed", "s-prog": "started", "s-gone": "cancelled"}
ITEMS = f"/api/v1/workspaces/personal/projects/{PROJECT}/work-items/"
HELLO = {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}}


class Plane(BaseHTTPRequestHandler):
    def answer(self):
        body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or "{}")
        state = GROUPS.get(self.path.strip("/").split("/")[-1])
        if self.path == ITEMS + "item-1/" and (self.command == "GET" or "labels" in body):
            with self.server.writer.open("a") as handle:
                try:
                    fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    self.server.unprotected.append(self.command)
                except BlockingIOError:
                    pass
        if self.command != "GET":
            self.server.writes.append((self.command, self.path, body))
        away = self.command == "GET" and self.server.away
        self.send_response(503 if away else 200)
        self.send_header("content-type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"id": "x", "name": "x", "color": "#000000", "group": state} if state else {"id": "item-1", "name": "an item"}).encode())

    do_GET = do_POST = do_PATCH = answer

    def log_message(self, *_):
        pass


def _build_venv(folder, program):
    subprocess.run([sys.executable, "-m", "venv", str(folder)], check=True, timeout=120)
    subprocess.run([str(folder / "bin/python"), "-m", "pip", "install", "--quiet", "--disable-pip-version-check", program], check=True, timeout=300)


class DoneRule(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        program = "plane-mcp-server==" + VERSION
        if shutil.which("uvx"):
            cls.python, cls.more = ["uvx", "--from", program, "python"], {"UV_CACHE_DIR": subprocess.run(["uv", "cache", "dir"], capture_output=True, text=True, check=True, timeout=60).stdout.strip()}
            return
        shared = source_tree.shared_root()
        if not os.environ.get("CI_OLD_SUITE") and shared is not None:
            venv = source_tree.build_once(shared / f"plane-mcp-venv-{VERSION}", lambda part, _final: _build_venv(part, program))
            cls.python, cls.more = [str(venv / "bin/python")], {}
            return
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        _build_venv(Path(folder.name), program)
        cls.python, cls.more = [folder.name + "/bin/python"], {}

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.plane = ThreadingHTTPServer(("127.0.0.1", 0), Plane)
        self.plane.writes, self.plane.away = [], False
        self.plane.writer = Path(folder.name) / ".local/state/agent-harness/plane-item.lock"
        self.plane.writer.parent.mkdir(parents=True)
        self.plane.unprotected = []
        threading.Thread(target=self.plane.serve_forever, daemon=True).start()
        self.addCleanup(self.plane.server_close)
        self.addCleanup(self.plane.shutdown)
        self.env = {"PATH": os.environ["PATH"], "HOME": folder.name, **self.more, "RUNTIME_DIRECTORY": folder.name, "PLANE_BASE_URL": f"http://127.0.0.1:{self.plane.server_port}",
                    "PLANE_API_KEY": "not-a-key", "PLANE_WORKSPACE_SLUG": "personal", "PYTHONDONTWRITEBYTECODE": "1"}

    def start(self, name, **more):
        """The copy as its start command runs it."""
        run = subprocess.Popen([*self.python, "-I", str(REPO / "dot_local/share" / name)], env=self.env, stderr=subprocess.DEVNULL, **more)
        self.addCleanup(run.wait, 30)
        self.addCleanup(run.terminate)
        return run

    def check(self, call):
        """`call(tool, arguments)` gives (refused, text)."""
        write = {"project_id": PROJECT, "workitem_id": "item-1"}
        for tool, given in (("workitem", {"action": "update", **write, "state": "s-done"}), ("workitem", {"action": "create", "project_id": PROJECT, "name": "x", "state": "s-done"}),
                            ("update_work_item", {"project_id": PROJECT, "work_item_id": "item-1", "state": "s-done"}), ("create_work_item", {"project_id": PROJECT, "name": "x", "state": "s-done"})):
            with self.subTest(tool, action=given.get("action")):
                refused, text = call(tool, given)
                self.assertTrue(refused, text)
                self.assertIn('plane-item transition <ITEM> --state Done --owner-has "', text)
        refused, text = call("workitem", {"action": "update", **write, "state": "s-gone"})
        self.assertTrue(refused, text)
        self.assertIn("--state Cancelled and --goes-on", text)
        self.assertEqual(self.plane.writes, [], "a refused call writes nothing")
        for given in ({"state": "s-prog"}, {"priority": "high"}):
            refused, text = call("workitem", {"action": "update", **write, **given})
            self.assertFalse(refused, text)
            self.assertEqual(self.plane.writes.pop(), ("PATCH", ITEMS + "item-1/", given))
        refused, text = call("workitem", {"action": "manage_label", **write, "add_label_id": PROJECT})
        self.assertFalse(refused, text)
        self.assertEqual(self.plane.writes.pop(), ("PATCH", ITEMS + "item-1/", {"labels": [PROJECT]}))
        self.assertEqual(self.plane.unprotected, [])
        self.plane.away = True
        self.assertTrue(call("workitem", {"action": "update", **write, "state": "s-done"})[0])
        self.assertEqual(self.plane.writes, [], "Plane does not say which group: nothing is written")

    def test_the_private_copy(self):
        run = self.start("plane-mcp/done_rule.py", stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(run.stdout.close)
        self.addCleanup(run.stdin.close)

        def say(message):
            run.stdin.write(json.dumps(message) + "\n")
            run.stdin.flush()

        def ask(message):
            say(message)
            for line in run.stdout:
                if json.loads(line).get("id") == message["id"]:
                    return json.loads(line)["result"]
            self.fail("the copy ended")

        ask(HELLO)
        say({"jsonrpc": "2.0", "method": "notifications/initialized"})

        def call(tool, given):
            result = ask({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": given}})
            return result.get("isError", False), json.dumps(result["content"]).replace('\\"', '"')
        self.check(call)

    @unittest.skipUnless(sys.platform == "linux", "the shared copy runs on Linux only")
    def test_the_shared_copy(self):
        with socket.create_server(("127.0.0.1", 0)) as listener:
            port = listener.getsockname()[1]
            # systemd hands the socket over as file 3
            self.start("plane-shared/server.py", stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, pass_fds=(3,), preexec_fn=lambda: os.dup2(listener.fileno(), 3))

            def call(tool, given):
                caller = http.client.HTTPConnection("127.0.0.1", port, timeout=100)
                self.addCleanup(caller.close)
                body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": given}})
                caller.request("POST", "/mcp", body, {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
                text = caller.getresponse().read().decode()
                result = json.loads(text[text.index("{"):])["result"]
                return result.get("isError", False), json.dumps(result["content"]).replace('\\"', '"')
            self.check(call)


if __name__ == "__main__":
    unittest.main()
