#!/usr/bin/env python3
"""The shared Plane copy's own code: who gets in, which key it starts with, and what its log says.

    python3 tests/plane-shared/test_service.py -v
"""
import asyncio
import contextlib
import importlib.machinery
import importlib.util
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SHARE = REPO / "dot_local/share/plane-shared"


def load(name, path):
    spec = importlib.util.spec_from_loader(name, importlib.machinery.SourceFileLoader(name, str(path)))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sys.dont_write_bytecode = True
server = load("plane_shared_server", SHARE / "server.py")
command = load("plane_shared_command", REPO / "dot_local/bin/executable_plane-shared")


class Scratch(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name)
        before = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(before)))
        os.environ.update(HOME=str(self.tmp), XDG_STATE_HOME=str(self.tmp / "state"), RUNTIME_DIRECTORY=str(self.tmp))

    def log(self):
        path = self.tmp / "state/agent-harness/plane-shared.jsonl"
        return [{k: v for k, v in json.loads(line).items() if k != "ts"} for line in path.read_text().splitlines()] if path.exists() else []


UNKNOWN = "could not find out which account is calling"


def broken_look(*_):
    raise RuntimeError("the look failed")


class WhoGetsIn(Scratch):
    def ask(self, look, headers=None, client=("127.0.0.1", 40000)):
        """One request through the guard. `look` gives the made-up answer of the look at the connection list; everything else is the service's own code."""
        sent = []

        async def let_in(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})

        async def send(message):
            sent.append(message)
        headers = {"host": "127.0.0.1:17713", **(headers or {})}
        scope = {"type": "http", "client": client, "headers": [(k.encode(), v.encode()) for k, v in headers.items()]}
        asyncio.run(server.Guard(let_in, 17713, look)(scope, None, send))
        return sent[0]["status"], sent[1]["body"].decode() if len(sent) > 1 else ""

    def test_the_owner_gets_in(self):
        self.assertEqual(self.ask(lambda *_: os.getuid())[0], 200)
        self.assertEqual(self.ask(lambda *_: os.getuid(), {"host": "localhost:17713"})[0], 200)
        self.assertEqual(self.log(), [])

    def test_only_the_owners_account_is_not_refused(self):
        headers = {"host": "127.0.0.1:17713"}
        for name, look, want in (("the owner", lambda: 1000, None), ("another account", lambda: 65534, "another account"), ("the administrator", lambda: 0, "another account"),
                                 ("not found", lambda: None, UNKNOWN), ("an error", broken_look, UNKNOWN)):
            with self.subTest(name):
                self.assertEqual(server.refusal(headers, 17713, "127.0.0.1", look, 1000), want)

    def test_a_caller_at_another_address_or_without_one_gets_403_without_a_look(self):
        looked = []
        for client in (("127.0.0.2", 40000), ("192.0.2.1", 40000), ("::1", 40000), None):
            with self.subTest(client):
                self.assertEqual(self.ask(lambda *_: looked.append(1), client=client), (403, "does not come from 127.0.0.1"))
        self.assertEqual(looked, [])

    def test_everybody_else_gets_403_and_one_log_line(self):
        cases = {"another account": (lambda *_: os.getuid() + 1, "another account"), "not found": (lambda *_: None, UNKNOWN), "an error": (broken_look, UNKNOWN)}
        if os.getuid():  # as the administrator, the administrator is the owner
            cases["the administrator"] = (lambda *_: 0, "another account")
        for name, (look, reason) in cases.items():
            with self.subTest(name):
                self.assertEqual(self.ask(look), (403, reason))
                self.assertEqual(self.log()[-1], {"event": "caller-refused", "reason": reason})
        self.assertEqual(len(self.log()), len(cases))

    def test_a_web_page_and_a_foreign_host_name_get_403_without_a_look(self):
        looked = []
        for headers, reason in (({"origin": "https://example.com"}, "comes from a web page"), ({"host": "evil.example:17713"}, "wrong host name"), ({"host": ""}, "wrong host name")):
            self.assertEqual(self.ask(lambda *_: looked.append(1), headers), (403, reason))
        self.assertEqual(looked, [])

    def test_a_slow_look_does_not_hold_up_another_caller(self):
        release, done = threading.Event(), []

        async def app(scope, receive, send):
            done.append(scope["client"][1])
            release.set()

        def account(caller, _):
            if caller == 1:
                release.wait(30)
            return os.getuid()

        async def both():
            guard = server.Guard(app, 17713, account)
            scope = {"type": "http", "headers": [(b"host", b"127.0.0.1:17713")]}
            await asyncio.gather(*(guard({**scope, "client": ("127.0.0.1", port)}, None, None) for port in (1, 2)))
        asyncio.run(both())
        self.assertEqual(done, [2, 1])

    @unittest.skipUnless(sys.platform == "linux", "reads Linux's connection list")
    def test_the_look_finds_a_live_caller_on_either_kind_of_socket_and_no_other(self):
        with socket.create_server(("127.0.0.1", 0)) as listener:
            me = listener.getsockname()[1]
            with socket.create_connection(("127.0.0.1", me)) as caller:
                self.assertEqual(server.account_of(caller.getsockname()[1], me), os.getuid())
                self.assertIsNone(server.account_of(caller.getsockname()[1], me + 1))
            self.assertIsNone(server.account_of(1, me))
            with contextlib.suppress(OSError), socket.socket(socket.AF_INET6) as caller:   # no IPv6 on this machine: nothing to look at
                caller.connect(("::ffff:127.0.0.1", me))
                self.assertEqual(server.account_of(caller.getsockname()[1], me), os.getuid())


@unittest.skipUnless(sys.platform == "linux", "the shared copy runs on Linux only")
class Key(Scratch):
    def start(self, op):
        """The service's start command with the real plane-mcp and the real key helper. The 12-hour store holds `old`; `uvx` only notes the key it was given."""
        at = {".local/share/plane-shared/start": SHARE / "executable_start", ".local/bin/plane-mcp": REPO / "dot_local/bin/executable_plane-mcp",
              ".local/user_scripts/op_read_cached.sh": REPO / "dot_local/user_scripts/executable_op_read_cached.sh"}
        texts = {**{k: v.read_text() for k, v in at.items()}, ".local/bin/op": "#!/bin/sh\n" + op,
                 ".local/bin/uvx": '#!/bin/sh\nprintf "%s|%s" "$PLANE_API_KEY" "$*" > "$HOME/started"\n', ".local/bin/agent-refuse": "#!/bin/sh\nexit 1\n"}
        for name, text in texts.items():
            (self.tmp / name).parent.mkdir(parents=True, exist_ok=True)
            (self.tmp / name).write_text(text)
            (self.tmp / name).chmod(0o755)
        store = self.tmp / ".cache/agent-harness/secrets/ref/developer/Plane API token/credential.v"
        store.parent.mkdir(parents=True, exist_ok=True)
        store.write_text("old")
        env = {"HOME": str(self.tmp), "PATH": f"{self.tmp}/.local/bin:/usr/bin:/bin", "OP_SERVICE_ACCOUNT_TOKEN": "fake"}
        done = subprocess.run([str(self.tmp / ".local/share/plane-shared/start")], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        self.assertNotIn("new", done.stdout + done.stderr)
        return (self.tmp / "started").read_text().split("|") if (self.tmp / "started").exists() else None

    def test_one_start_takes_the_new_key_although_the_store_still_holds_the_old_one(self):
        key, words = self.start("printf new\n")
        self.assertEqual(key, "new")
        self.assertRegex(words, r"^--from plane-mcp-server==[\d.]+ python -I \S+/server\.py$")

    def test_a_key_that_plane_refuses_is_a_failed_start_and_plane_away_is_not(self):
        class Plane(BaseHTTPRequestHandler):
            def do_GET(self):
                asked.append((self.path, self.headers["X-API-Key"]))
                self.send_response(code)
                self.end_headers()

            def log_message(self, *_):
                pass
        asked = []
        plane = HTTPServer(("127.0.0.1", 0), Plane)
        threading.Thread(target=plane.serve_forever, daemon=True).start()
        os.environ.update(PLANE_BASE_URL=f"http://127.0.0.1:{plane.server_port}", PLANE_API_KEY="old", no_proxy="*")
        os.environ.pop("PLANE_INTERNAL_BASE_URL", None)
        for code, refused in ((401, True), (403, True), (502, False), (200, False)):
            with self.subTest(code):
                self.assertEqual(server.key_refused(), refused)
        self.assertEqual(asked, [("/api/v1/users/me/", "old")] * 4)
        plane.shutdown()
        plane.server_close()
        self.assertFalse(server.key_refused(), "nobody answers at that address any more")


class Log(Scratch):
    def test_a_stop_and_a_failed_start_are_told_apart(self):
        os.environ.update(SERVICE_RESULT="exit-code", EXIT_STATUS="1")
        (self.tmp / "ready").touch()
        server.stopped()
        server.stopped()
        self.assertEqual([row["event"] for row in self.log()], ["stopped", "start-failed"])

    def test_outages_over_a_minute_are_counted_from_the_log(self):
        def rows(*events):
            return [{"ts": f"2026-01-01T00:{at // 60:02}:{at % 60:02}+00:00", **row} for at, row in events]
        failed, started, crash = {"event": "start-failed"}, {"event": "started"}, {"event": "stopped", "result": "exit-code"}
        for name, events, want in (("quick return", [(0, crash), (30, started)], (0, 30)),
                                   ("one long outage, not one a try", [(0, failed), (20, failed), (90, started)], (1, 90)),
                                   ("a clean stop is none", [(0, {"event": "stopped", "result": "success"}), (900, started)], (0, 0)),
                                   ("off ends it", [(0, crash), (90, {"event": "off", "in_use": False}), (900, started)], (1, 90)),
                                   ("never turned on: nobody was without", [(0, failed), (50, {"event": "on", "in_use": False})], (0, 50))):
            with self.subTest(name):
                self.assertEqual(command.outages(rows(*events), 0), want)


if __name__ == "__main__":
    unittest.main()
