#!/usr/bin/env python3
"""The caller's address through the real web server (uvicorn, pinned in uvicorn.txt and fetched with pip, or uv where there is no pip): no header can name another one.

    python3 tests/plane-shared/test_address.py -v
"""
import http.client
import importlib.util
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("plane_shared_server", HERE.parents[1] / "dot_local/share/plane-shared/server.py")
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)


async def let_in(scope, receive, send):
    if scope["type"] == "http":
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"0")]})
        await send({"type": "http.response.body", "body": b""})


class Address(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        before = dict(os.environ)
        cls.addClassCleanup(lambda: (os.environ.clear(), os.environ.update(before)))
        get = [sys.executable, "-m", "pip"] if importlib.util.find_spec("pip") else ["uv", "pip"]
        subprocess.run([*get, "install", "--quiet", "--target", folder.name + "/lib", "--require-hashes", "-r", str(HERE / "uvicorn.txt")], check=True, timeout=300)
        os.environ["XDG_STATE_HOME"] = folder.name + "/state"
        sys.path.insert(0, folder.name + "/lib")
        cls.addClassCleanup(sys.path.remove, folder.name + "/lib")

    def call(self, look, **headers):
        """One call over a real connection to the real web server with the service's own settings. Returns the status and the caller's port."""
        import uvicorn

        with socket.create_server(("127.0.0.1", 0)) as listener:
            port = listener.getsockname()[1]
            web = uvicorn.Server(server.web_server(server.Guard(let_in, port, look)))
            running = threading.Thread(target=web.run, kwargs={"sockets": [listener]})
            running.start()
            try:
                caller = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
                caller.request("POST", "/mcp", b"", {name.replace("_", "-"): value for name, value in headers.items()})
                mine = caller.sock.getsockname()[1]
                return caller.getresponse().status, mine
            finally:
                caller.close()
                web.should_exit = True
                running.join()

    @unittest.skipUnless(sys.platform == "linux", "reads Linux's connection list")
    def test_the_real_look_finds_the_owner_whatever_address_a_header_names(self):
        self.assertEqual(self.call(server.account_of)[0], 200)
        self.assertEqual(self.call(server.account_of, X_Forwarded_For="127.0.0.1:1")[0], 200)

    def test_another_account_does_not_get_in_by_naming_a_connection_of_the_owner(self):
        asked = []

        def look(port, _):
            asked.append(port)
            return os.getuid() if port == 1 else os.getuid() + 1
        for headers in ({"X_Forwarded_For": "127.0.0.1:1"}, {"Forwarded": 'for="127.0.0.1:1"'}, {"X_Real_IP": "127.0.0.1:1"}, {"Connection": "Upgrade", "Upgrade": "websocket"}):
            with self.subTest(headers):
                status, mine = self.call(look, **headers)
                self.assertEqual((status, asked[-1]), (403, mine))


if __name__ == "__main__":
    unittest.main()
