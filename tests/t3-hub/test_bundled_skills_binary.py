"""What the installed Claude Code offers the model: on a personal machine every tool but the six its settings switch off, and under the work computer's seat files no bundled skill.

.chezmoitemplates/fleet_seat keeps Claude Code's bundled skills on (with disableBundledSkills true the Workflow tool carries its whole 20K-char
authoring reference in every request) and turns every bundled skill but workflow-authoring off by name, because skillOverrides has no wildcard.
A Claude Code update that adds a bundled skill would show it in every seat's first request until its name is added, so this test runs the
installed binary against each rendered seat file and fails naming the skill.

The binary runs in a throwaway HOME and talks to a local stand-in for the API (no network, no key); the test reads the first request it sends. For the tool
comparison it has a fake login and the stand-in answers as api.anthropic.com over TLS (certificate made with openssl), because only such a run is offered Artifact.
It skips when no claude binary is found (CI has none): it is a local check, run it after a Claude Code update. CLAUDE_BINARY names a binary explicitly.
"""
import http.server
import json
import os
import re
import ssl
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

from test_fizzy_grove_binary import find_binary
import test_t3_hub as hub  # a module import, so its test classes are not collected a second time here
from test_t3_hub import FIXTURE, KEEP, UNUSED_TOOLS, WORK, expected_deny, fleet_env, run_script

# A login that exists nowhere, and the name T3 gives its sessions. Claude Code offers Artifact only to a session with both that also reaches Anthropic's own
# address; an API key, a plain `claude -p` or another base URL never gets it.
FAKE_LOGIN = {"claudeAiOauth": {"accessToken": "sk-ant-oat01-fake", "refreshToken": "sk-ant-ort01-fake", "expiresAt": 4102444800000, "scopes": ["user:inference", "user:profile"], "subscriptionType": "max"}}
FAKE_ACCOUNT = {"hasCompletedOnboarding": True, "oauthAccount": {"accountUuid": "00000000-0000-4000-8000-000000000001", "organizationUuid": "00000000-0000-4000-8000-000000000002", "emailAddress": "t@example.com",
                                                               "organizationType": "claude_max"}}
LIST_HEAD = "The following skills are available for use with the Skill tool:"
EVENTS = [("message_start", {"type": "message_start", "message": {"id": "m", "type": "message", "role": "assistant", "model": "x", "content": [], "stop_reason": None, "usage": {"input_tokens": 1, "output_tokens": 1}}}),
          ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
          ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}}),
          ("content_block_stop", {"type": "content_block_stop", "index": 0}),
          ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 1}}),
          ("message_stop", {"type": "message_stop"})]


class StandIn(http.server.BaseHTTPRequestHandler):
    """Answers every message with 'ok' as a stream and keeps the request bodies."""
    protocol_version = "HTTP/1.1"
    bodies = []
    tls = None  # a server context: then it is also a proxy that answers for every host itself, so nothing leaves the machine

    def do_CONNECT(self):
        if self.tls is None:
            return self.send_error(502)
        self.send_response(200)
        self.end_headers()
        self.connection = self.tls.wrap_socket(self.connection, server_side=True)
        self.rfile, self.wfile = self.connection.makefile("rb"), self.connection.makefile("wb", buffering=0)
        self.close_connection = False

    def do_GET(self):
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    def handle(self):
        try:
            super().handle()
        except OSError:
            pass  # Claude Code closes its side calls when the answer is in
        finally:
            self.connection.close()  # after do_CONNECT this is the TLS socket, which the server does not know

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("content-length", 0)))
        if self.path.startswith("/v1/messages") and "count_tokens" not in self.path:
            self.bodies.append(json.loads(body))
        out = b"".join(("event: %s\ndata: %s\n\n" % (e, json.dumps(d))).encode() for e, d in EVENTS)
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("content-length", str(len(out)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(out)
        self.close_connection = True

    def log_message(self, *args):
        pass


def certificate(folder):
    """A throwaway certificate for api.anthropic.com in folder: (the file Claude Code is told to trust, the stand-in's TLS context)."""
    key, cert = str(Path(folder) / "key.pem"), str(Path(folder) / "cert.pem")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=stand-in", "-addext", "subjectAltName=DNS:api.anthropic.com", "-keyout", key, "-out", cert],
                   check=True, capture_output=True, timeout=60)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    return cert, context


def user_settings(env):
    """The user-level settings file that an apply writes on a new personal machine. Its hooks are left out: they are not under test and would run."""
    settings = json.loads(run_script(env.render("dot_claude/modify_settings.json.tmpl"), "{}"))
    settings.pop("hooks", None)
    return settings


def first_request(binary, settings, login=False, extra_env=None, user=None):
    """The model request with the most tools (the main one, not a title or quota call) from one `claude -p` under settings (a file or JSON text).
    With login it runs as a T3 session with the fake login and an advisor model switched on (Claude Code 2.1.355 offers the fake login no Advisor without both; a real login gets it), and the stand-in answers as
    api.anthropic.com. extra_env is what the T3 set-up adds to the environment; user is the user-level settings, by default only an advisor model."""
    StandIn.bodies = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), StandIn)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    try:
        with tempfile.TemporaryDirectory() as home:
            url = "http://127.0.0.1:%d" % server.server_address[1]
            env = {"PATH": os.environ["PATH"], "HOME": home}
            if login:
                (Path(home) / ".claude").mkdir()
                (Path(home) / ".claude/.credentials.json").write_text(json.dumps(FAKE_LOGIN))
                (Path(home) / ".claude.json").write_text(json.dumps(FAKE_ACCOUNT))
                (Path(home) / ".claude/settings.json").write_text(json.dumps(user or {"advisorModel": "claude-fable-5-2"}))
                cert, StandIn.tls = certificate(home)
                env.update(CLAUDE_CODE_ENTRYPOINT="t3-code", HTTPS_PROXY=url, NODE_EXTRA_CA_CERTS=cert, CLAUDE_CODE_ENABLE_DEPRECATED_ADVISOR="1", **(extra_env or {}))
            else:
                env.update(ANTHROPIC_BASE_URL=url, ANTHROPIC_API_KEY="x", CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1")
            subprocess.run([str(binary), "-p", "--model", "claude-haiku-5-5", "--settings", str(settings)], input="hi", env=env, capture_output=True, text=True, timeout=120, cwd=home)
    finally:
        StandIn.tls = None
        server.shutdown()
        server.server_close()
    return max(StandIn.bodies, key=lambda b: len(b.get("tools", [])))


def listed_skills(request):
    """The skill names in the listing block of the request."""
    names = []
    for message in request["messages"]:
        parts = message["content"] if isinstance(message["content"], list) else [{"text": message["content"]}]
        for part in parts:
            text = part.get("text", "")
            if LIST_HEAD in text:
                names += re.findall(r"(?m)^- ([A-Za-z0-9:_-]+):", text.split(LIST_HEAD, 1)[1].split("<total_tokens>")[0])
    return names


def offered_tools(request):
    """Every tool the model can reach from the request: the ones sent whole, and the ones only named in the text that ToolSearch loads later."""
    texts = [part["text"] for message in request["messages"] for part in (message["content"] if isinstance(message["content"], list) else [{"text": message["content"]}]) if part.get("text")]
    later = [name for text in texts for block in re.findall(r"deferred tools are now available via ToolSearch\.[^\n]*\n((?:\w+\n)+)", text) for name in block.split()]
    return {t["name"] for t in request["tools"]} | set(later)


class BundledSkillsBinaryTest(unittest.TestCase):
    def test_the_one_claude_set_up_has_every_tool_but_the_six_switched_off(self):
        binary = find_binary()
        if binary is None:
            self.skipTest("no claude binary found (set CLAUDE_BINARY to check one)")
        everything = offered_tools(first_request(binary, "{}", login=True))
        self.assertIn("Artifact", everything, "Claude Code %s no longer offers Artifact to a T3 session with a login, so this test cannot tell whether a session lost it" % binary)
        self.assertIn("WebFetch", everything, "the list of tools ToolSearch loads later was not found in the request of Claude Code %s" % binary)
        # one tool sent whole and one only named: a denial of either must show, or the comparison below proves nothing
        denied = offered_tools(first_request(binary, '{"permissions": {"deny": ["Artifact", "WebFetch"]}}', login=True))
        self.assertEqual(everything - denied, {"Artifact", "WebFetch"})
        self.assertIn("advisor", everything, "Claude Code %s offers no Advisor to a run with an advisor model, so this test cannot tell whether a session lost it" % binary)
        script, _ = hub.LinuxSettingsTest().render()
        shared = json.loads(run_script(script, FIXTURE))["providerInstances"]["claudeAgent"]
        self.assertNotIn("--settings", shared["config"].get("launchArgs", ""))
        env = fleet_env("personal")
        try:
            offered = offered_tools(first_request(binary, "{}", login=True, extra_env={e["name"]: e["value"] for e in shared["environment"]}, user=user_settings(env)))
        finally:
            env.close()
        self.assertEqual(everything - offered, UNUSED_TOOLS | {"Artifact", "advisor"})

    def test_every_bundled_skill_is_off_in_every_seat_file(self):
        binary = find_binary()
        if binary is None:
            self.skipTest("no claude binary found (set CLAUDE_BINARY to check one)")
        env = fleet_env(WORK)
        try:
            for seat in sorted(KEEP):
                seat_file = env.home / ("seat-%s.json" % seat)
                seat_file.write_text(env.render("dot_claude/fleet/seat-%s.json.tmpl" % seat))
                request = first_request(binary, seat_file)
                # the throwaway HOME has no personal skills, so whatever is listed is a bundled (or built-in) skill
                extra = sorted(set(listed_skills(request)))
                self.assertEqual(extra, [], "Claude Code %s lists %s to a %s seat. Add each to $bundledOff in .chezmoitemplates/fleet_seat and to BUNDLED_OFF in "
                                 "tests/t3-hub/test_t3_hub.py (a bundled skill nobody turned off is a listing in every request of every seat)." % (binary, extra, seat))
                tools = {t["name"] for t in request["tools"]}
                self.assertEqual(sorted(tools & set(expected_deny(seat))), [], "Claude Code %s offers seat %s tools that its file denies" % (binary, seat))
        finally:
            env.close()


if __name__ == "__main__":
    unittest.main()
