"""Reuse the CLI's workflow read interface on one disposable loopback server."""
import contextlib
import http.client
import itertools
import json
import subprocess


@contextlib.contextmanager
def workflow_reads(binary, base, port):
    def auth(*args):
        return subprocess.check_output([binary, "auth", "session", *args, "--base-dir", base],
                                       text=True, timeout=60)

    issued = json.loads(auth("issue", "--subject", "mcp-client", "--scope", "orchestration:read",
                             "--ttl", "15m", "--json"))
    try:
        assert issued["subject"] == "mcp-client" and issued["scopes"] == ["orchestration:read"]
        headers = {"Authorization": "Bearer " + issued["token"], "Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream"}
        ids = itertools.count(1)

        def rpc(method, params, notification=False):
            request = dict(jsonrpc="2.0", method=method, params=params)
            if not notification:
                request["id"] = next(ids)
            with contextlib.closing(http.client.HTTPConnection("127.0.0.1", port, timeout=30)) as conn:
                conn.request("POST", "/mcp", json.dumps(request), headers)
                response = conn.getresponse()
                assert 200 <= response.status < 300, f"{method} HTTP {response.status}"
                if method == "initialize" and response.getheader("Mcp-Session-Id"):
                    headers["Mcp-Session-Id"] = response.getheader("Mcp-Session-Id")
                if notification:
                    return
                if response.headers.get_content_type() == "text/event-stream":
                    events = (json.loads(line[5:]) for line in response if line.startswith(b"data:"))
                    reply = next(event for event in events if event.get("id") == request["id"])
                else:
                    reply = json.load(response)
                assert reply["id"] == request["id"] and "result" in reply, f"invalid {method} reply"
                return reply["result"]

        init = rpc("initialize", dict(protocolVersion="2025-11-25", capabilities={},
                                      clientInfo=dict(name="scratch-watchdog", version="1")))
        headers["MCP-Protocol-Version"] = init["protocolVersion"]
        rpc("notifications/initialized", {}, notification=True)

        def read(action, **params):
            assert action in {"read", "questions", "list"}
            result = rpc("tools/call", dict(name="t3_workflow", arguments=dict(action=action, **params)))
            assert not result.get("isError"), f"workflow {action} failed"
            return result["structuredContent"]

        yield read
    finally:
        assert "Revoked session" in auth("revoke", issued["sessionId"]), "read session revocation failed"
