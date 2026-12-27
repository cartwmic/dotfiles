"""Shared fixtures for the shartifacts Lock 3 tests: a fake shartifacts server (real HTTP on 127.0.0.1) and a fake `vouch` command.

The fake vouch signs a file off only when the sha256 of its bytes is in the file named by FAKE_VOUCHED (one hash per line). For a hash in FAKE_UNSIGNED it exits 0
without `sign_off`, so a caller that reads only the exit code is caught. Everything else exits 1, as the real one does.
"""
import hashlib
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HOOKS_SOURCE = ROOT / "dot_local/share/agent-harness/hooks"
PUBLISH = ROOT / "dot_local/bin/executable_shartifact-publish"

FAKE_VOUCH = """#!/usr/bin/env python3
import hashlib, os, sys
import json
args = sys.argv[1:]
if len(args) != 3 or args[:2] != ["verify", "--json"]:
    sys.exit(2)
path = args[2]


def answer(state, sign_off, code):
    print(json.dumps({"file": path, "sha256": digest, "state": state, "failed": [], "lacking": [], "sign_off": sign_off}))
    sys.exit(code)


digest = None
try:
    digest = hashlib.sha256(open(path, "rb").read()).hexdigest()
except OSError:
    answer("not-recorded", False, 1)
def listed(name):
    p = os.environ.get(name)
    return bool(p) and os.path.exists(p) and digest in open(p).read().split()
if listed("FAKE_VOUCHED"):
    answer("passed", True, 0)
if listed("FAKE_UNSIGNED"):
    answer("failed", False, 0)
answer("failed", False, 1)
"""


class FakeShartifacts:
    """POST /api/artifacts stores an artifact; GET /api/artifacts/<id> answers it like the real service ({id, revisions:[{version,title,kind,content}]})."""

    def __init__(self):
        self.artifacts, self.posts, self.fail_get, self.fail_post = {}, [], False, False
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, code, payload):
                body = json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                outer.writer = (self.headers.get("X-Origin"), self.headers.get("X-Thread"), self.headers.get("X-Writer-Status"))
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.posts.append(body)
                if outer.fail_post:
                    return self.reply(500, {"error": "boom"})
                art_id = "art%04d" % (len(outer.artifacts) + 1)
                outer.artifacts[art_id] = {"id": art_id, "revisions": [{"version": 1, **{k: body[k] for k in ("title", "kind", "content")}}]}
                self.reply(200, outer.artifacts[art_id])

            def do_GET(self):
                art_id = self.path.rstrip("/").split("/")[-1]
                if outer.fail_get or art_id not in outer.artifacts:
                    return self.reply(404, {"error": "not found"})
                self.reply(200, outer.artifacts[art_id])

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d/api/artifacts" % self.server.server_port
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def add(self, title, content, kind="markdown"):
        art_id = "art%04d" % (len(self.artifacts) + 1)
        self.artifacts[art_id] = {"id": art_id, "revisions": [{"version": 1, "title": title, "kind": kind, "content": content}]}
        return art_id

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def write_fake_vouch(directory):
    path = Path(directory) / "vouch"
    path.write_text(FAKE_VOUCH)
    path.chmod(0o755)
    return path
