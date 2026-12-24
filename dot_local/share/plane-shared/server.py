"""The one shared copy of the Plane tools: the official Plane MCP program (plane-mcp-server) with our rule for Done (../plane-mcp/done_rule.py), served on the socket systemd hands over (docs/plane-shared.md).

`server.py` serves. `server.py stopped` is the service's ExecStopPost and only writes the log line of a stop or a failed start.
Log: one JSON line per start, failed start, stop and refused caller in ~/.local/state/agent-harness/plane-shared.jsonl. Never what was sent, never the key.
"""
import asyncio
import datetime
import json
import logging
import os
import socket
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

CALLS_AT_ONCE = 200  # the Plane program does 40 at a time by itself, so 40 slow calls would hold up every other session
LOOKS = 4
IPV4, IPV6 = "0100007F", "0000000000000000FFFF00000100007F"  # 127.0.0.1 as /proc/net/tcp and /proc/net/tcp6 write it


def log(event, **fields):
    """Best effort: a line that cannot be written changes nothing."""
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "agent-harness"
    row = {"ts": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds"), "event": event, **fields}
    try:
        state.mkdir(parents=True, exist_ok=True)
        fd = os.open(state / "plane-shared.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(row) + "\n")
    except OSError:
        pass


def account_in(lines, address, port, me):
    """The account that holds the caller's end of the connection `address`:port -> `address`:me, from the lines of the system's connection list; None when it is not there."""
    caller, here = f"{address}:{port:04X}", f"{address}:{me:04X}"
    for line in lines:
        fields = line.split()
        if len(fields) > 7 and fields[1] == caller and fields[2] == here:
            return int(fields[7])
    return None


def account_of(port, me):
    """Which account calls from `port`, or None when it cannot be found out. The list can skip a line while other connections open and close, so look again before
    saying no. The second file holds callers that use an IPv6 socket for the IPv4 address."""
    for _ in range(LOOKS):
        for name, address in (("tcp", IPV4), ("tcp6", IPV6)):
            try:
                with open("/proc/net/" + name) as lines:
                    account = account_in(lines, address, port, me)
            except (OSError, ValueError):
                continue
            if account is not None:
                return account
    return None


def refusal(headers, port, address, account, owner):
    """Why this request is refused, or None. `account` looks up who calls by the port alone, at 127.0.0.1; it is asked only when the headers pass and the caller's own
    address is that one. At another address of this machine the same port can belong to somebody else."""
    if headers.get("host") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
        return "wrong host name"
    if "origin" in headers:
        return "comes from a web page"
    if address != "127.0.0.1":
        return "does not come from 127.0.0.1"
    try:
        uid = account()
    except Exception:  # whatever went wrong, nobody gets in unseen
        uid = None
    if uid is None:
        return "could not find out which account is calling"
    return None if uid == owner else "another account"


class Guard:
    """Lets only programs of this account through. The look at the connection list runs in its own few threads, so it neither holds up other calls nor waits behind them."""

    def __init__(self, app, port, look=account_of):
        self.app, self.port, self.look, self.threads = app, port, look, ThreadPoolExecutor(8)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        address, caller = scope.get("client") or ("", 0)
        why = await asyncio.get_running_loop().run_in_executor(self.threads, refusal, headers, self.port, address, lambda: self.look(caller, self.port), os.getuid())
        if why is None:
            return await self.app(scope, receive, send)
        log("caller-refused", reason=why)
        await send({"type": "http.response.start", "status": 403, "headers": [(b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": why.encode()})


def key_refused():
    """True when Plane itself refuses the key: then this start fails and the next one reads the key again. With Plane away nobody can tell, so the service starts."""
    base = os.environ.get("PLANE_INTERNAL_BASE_URL") or os.environ["PLANE_BASE_URL"]
    ask = urllib.request.Request(base + "/api/v1/users/me/", headers={"X-API-Key": os.environ["PLANE_API_KEY"]})
    try:
        urllib.request.urlopen(ask, timeout=10).close()
    except urllib.error.HTTPError as e:
        with e:
            return e.code in (401, 403)
    except OSError:
        pass
    return False


def ready_file():
    return Path(os.environ["RUNTIME_DIRECTORY"]) / "ready"


def web_server(app):
    """uvicorn's settings. By default it believes X-Forwarded-For from this machine and passes the address in that header on as the caller's: then any program could
    name the owner's connection. The address must be the connection's own. Without `ws` an upgrade is an ordinary request, so the guard sees every one."""
    import uvicorn

    return uvicorn.Config(app, log_level="warning", access_log=False, timeout_graceful_shutdown=10, proxy_headers=False, ws="none")


def serve():
    if key_refused():
        sys.exit("Plane refused the key")
    import anyio.to_thread
    import uvicorn
    sys.path.append(str(Path(__file__).resolve().parents[1] / "plane-mcp"))
    from done_rule import plane_tools

    class Server(uvicorn.Server):
        async def startup(self, sockets=None):
            anyio.to_thread.current_default_thread_limiter().total_tokens = CALLS_AT_ONCE
            await super().startup(sockets)
            if self.started:
                logging.disable()  # the Plane program writes calls, and Plane's answer to a failed one, to its output: the journal must not get them, and the caller has the error
                ready_file().touch()
                log("started")

    async def run():
        listener = socket.socket(fileno=3)  # systemd's first socket
        app = Guard(plane_tools().http_app(stateless_http=True), listener.getsockname()[1])
        await Server(web_server(app)).serve(sockets=[listener])

    asyncio.run(run())


def stopped():
    """systemd says how the run ended; the ready file says whether it ever served. It goes here: systemd keeps the folder over a restart."""
    served = ready_file().exists()
    ready_file().unlink(missing_ok=True)
    log("stopped" if served else "start-failed", result=os.environ.get("SERVICE_RESULT", ""), status=os.environ.get("EXIT_STATUS", ""))


if __name__ == "__main__":
    stopped() if sys.argv[1:] == ["stopped"] else serve()
