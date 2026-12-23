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
import types
import unittest
from pathlib import Path
from unittest import mock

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


def fake_anyio():
    """The one thing the guard uses of anyio (a library of the Plane program): run a function in a thread."""
    async def run_sync(function, *args, limiter=None):
        return await asyncio.to_thread(function, *args)
    package, to_thread = types.ModuleType("anyio"), types.ModuleType("anyio.to_thread")
    package.CapacityLimiter, package.to_thread, to_thread.run_sync = (lambda n: n), to_thread, run_sync
    return mock.patch.dict(sys.modules, {"anyio": package, "anyio.to_thread": to_thread})


class Scratch(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name)
        patch = mock.patch.dict(os.environ, {"HOME": str(self.tmp), "XDG_STATE_HOME": str(self.tmp / "state"), "RUNTIME_DIRECTORY": str(self.tmp)})
        patch.start()
        self.addCleanup(patch.stop)

    def log(self):
        path = self.tmp / "state/agent-harness/plane-shared.jsonl"
        return [{k: v for k, v in json.loads(line).items() if k != "ts"} for line in path.read_text().splitlines()] if path.exists() else []


class WhoGetsIn(Scratch):
    def ask(self, account, headers=None, app=None):
        """One request through the guard. `account` is the made-up answer of the look at the connection list; everything else is the service's own code."""
        sent = []

        async def let_in(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})

        async def send(message):
            sent.append(message)
        headers = {"host": "127.0.0.1:17713", **(headers or {})}
        scope = {"type": "http", "client": ("127.0.0.1", 40000), "headers": [(k.encode(), v.encode()) for k, v in headers.items()]}
        with fake_anyio(), mock.patch.object(server, "account_of", account):
            asyncio.run(server.Guard(let_in, 17713)(scope, None, send))
        return sent[0]["status"], sent[1]["body"].decode() if len(sent) > 1 else ""

    def test_the_owner_gets_in(self):
        self.assertEqual(self.ask(lambda *_: os.getuid())[0], 200)
        self.assertEqual(self.ask(lambda *_: os.getuid(), {"host": "localhost:17713"})[0], 200)
        self.assertEqual(self.log(), [])

    def test_everybody_else_gets_403_and_one_log_line(self):
        def error(*_):
            raise RuntimeError("the look failed")
        unknown = "could not find out which account is calling"
        cases = {"another account": (lambda *_: 65534, "another account"), "the administrator": (lambda *_: 0, "another account"), "not found": (lambda *_: None, unknown), "an error": (error, unknown)}
        for name, (account, reason) in cases.items():
            with self.subTest(name), mock.patch.object(server.os, "getuid", lambda: 1000):
                self.assertEqual(self.ask(account), (403, reason))
                self.assertEqual(self.log()[-1], {"event": "caller-refused", "reason": reason})
        self.assertEqual(len(self.log()), len(cases))

    def test_a_web_page_and_a_foreign_host_name_get_403_without_a_look(self):
        def no_look(*_):
            raise AssertionError("looked")
        for headers, reason in (({"origin": "https://example.com"}, "comes from a web page"), ({"host": "evil.example:17713"}, "wrong host name"), ({"host": ""}, "wrong host name")):
            self.assertEqual(self.ask(no_look, headers), (403, reason))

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
            guard = server.Guard(app, 17713)
            scope = {"type": "http", "headers": [(b"host", b"127.0.0.1:17713")]}
            await asyncio.gather(*(guard({**scope, "client": ("127.0.0.1", port)}, None, None) for port in (1, 2)))
        with fake_anyio(), mock.patch.object(server, "account_of", account):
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
        import urllib.error
        env = {"PLANE_BASE_URL": "http://127.0.0.1:1", "PLANE_API_KEY": "old"}
        for answer, refused in ((urllib.error.HTTPError("", 401, "", {}, None), True), (urllib.error.HTTPError("", 403, "", {}, None), True),
                                (urllib.error.HTTPError("", 502, "", {}, None), False), (urllib.error.URLError("away"), False)):
            with mock.patch.dict(os.environ, env), mock.patch.object(server.urllib.request, "urlopen", side_effect=answer):
                self.assertEqual(server.key_refused(), refused)


class Log(Scratch):
    def test_a_stop_and_a_failed_start_are_told_apart(self):
        with mock.patch.dict(os.environ, {"SERVICE_RESULT": "exit-code", "EXIT_STATUS": "1"}):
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
