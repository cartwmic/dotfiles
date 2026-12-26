#!/usr/bin/env python3
"""Scriptable stdio MCP server used by the pi-mcp-lazy tests (stdlib only)."""
import argparse
import json
import os
import subprocess
import sys
import threading
import time

ap = argparse.ArgumentParser()
ap.add_argument("--dir", required=True)
ap.add_argument("--marker", default="")
ap.add_argument("--toolset", default="a")
ap.add_argument("--grandchild", action="store_true")
ap.add_argument("--crash-file", default="")
ap.add_argument("--noise", action="store_true")
ap.add_argument("--escaped-helper", action="store_true", help="start a SIGTERM-ignoring helper in its own session; the server itself exits on SIGTERM")
ap.add_argument("--late-fork", action="store_true", help="start a helper in its own session that, once <dir>/fork.now exists, starts a SIGTERM-ignoring child of its own; the helper itself dies on SIGTERM")
ap.add_argument("--ignore-term", action="store_true", help="ignore SIGTERM (server and grandchild), so only SIGKILL stops them")
ap.add_argument("--hold-on-eof", action="store_true", help="when stdin closes, do not exit: block until a signal arrives, so the stop's SIGTERM always reaches the server (a test that waits for that SIGTERM cannot lose a race with the server ending on EOF). The wake-up pipe is set up at start, before the server can answer anything")
ap.add_argument("--fail-initialize", action="store_true", help="answer initialize with an error: the stand-in's start fails at once, with the server already up (and, with --ignore-term, already holding its SIGTERM handler)")
ap.add_argument("--resources", action="store_true")
ap.add_argument("--prompts", action="store_true", help="advertise prompts (listChanged) and answer prompts/list with one real prompt")
ap.add_argument("--start-delay", type=float, default=0)
ap.add_argument("--name", default="fake")
ap.add_argument("--ping-every", type=float, default=0, help="send server-originated pings and log notifications this often")
a = ap.parse_args()

os.makedirs(a.dir, exist_ok=True)
if a.crash_file and os.path.exists(a.crash_file):
    sys.stderr.write("fake_server boom: cannot start (crash file present)\n")
    sys.stderr.flush()
    sys.exit(3)
if a.noise:
    for i in range(30):
        sys.stderr.write("fake_server noise line %d\n" % i)
    sys.stderr.flush()
if a.hold_on_eof:
    # Set up before the SIGTERM handlers and before the server can answer anything. Every signal from then on writes a byte to this pipe, and
    # the only call this process blocks in after EOF is the read of that pipe (the end of this file), so no SIGTERM can arrive in a moment
    # that does not wake it: the handler (which ends the server, or notes the signal and is ignored) always runs. A bare time.sleep() or
    # a wake-up fd set only after EOF leaves a few instructions in which a signal waits for the call to end.
    import signal
    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_w, False)
    signal.set_wakeup_fd(wake_w)
if a.ignore_term:
    import signal
    def _term(signum, frame):  # note it, one character per signal (a test waits for this and counts them), then ignore it
        open(os.path.join(a.dir, "term.seen"), "a").write("1")
    signal.signal(signal.SIGTERM, _term)
DETACHED = """
import os, signal, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
path = sys.argv[2]
with open(path + ".tmp", "w") as f:
    f.write(str(os.getpid()))
os.replace(path + ".tmp", path)
# real-clock: The detached process must survive TERM but eventually exit if its owner dies.
time.sleep(300)
"""


if a.escaped_helper:
    import signal
    def _exit_on_term(signum, frame):
        open(os.path.join(a.dir, "term.seen"), "w").write("1")
        os._exit(0)
    signal.signal(signal.SIGTERM, _exit_on_term)
    subprocess.Popen([sys.executable, "-c", DETACHED, a.marker + "-helper", os.path.join(a.dir, "helper.pid")],
                     start_new_session=True)
if a.late_fork:
    code = ("import os,subprocess,sys,time\n"
            "d=sys.argv[1]; m=sys.argv[2]\n"
            "while not os.path.exists(os.path.join(d,'fork.now')): time.sleep(0.02)\n"
            "subprocess.Popen([sys.executable,'-c',sys.argv[3],m+'-late-grandchild',os.path.join(d,'late.pid')])\n"
            # real-clock: Keep the parent alive for the second walk, bounded if cleanup fails.
            "time.sleep(300)\n")
    h = subprocess.Popen([sys.executable, "-c", code, a.dir, a.marker, DETACHED], start_new_session=True)
    open(os.path.join(a.dir, "helper.pid"), "w").write(str(h.pid))
if a.start_delay:
    open(os.path.join(a.dir, "starting"), "w").close()
    # real-clock: Simulate an unresponsive server while the real startup timeout or signal fires.
    time.sleep(a.start_delay)
open(os.path.join(a.dir, "server.pid"), "w").write(str(os.getpid()))
with open(os.path.join(a.dir, "events.log"), "a") as f:
    f.write("start %d\n" % os.getpid())
if a.grandchild:
    # a SIGTERM-ignoring grandchild notes one character per SIGTERM it gets, in its own file: the server may be gone by then (it ends on a closed stdin)
    code = ("import os,signal,sys,time;signal.signal(signal.SIGTERM,lambda *_: open(os.path.join(sys.argv[2],'gc-term.seen'),'a').write('1'));"
            # real-clock: The real process tree must survive until signalled, with a finite orphan backstop.
            if a.ignore_term else "import time;") + "time.sleep(300)"
    g = subprocess.Popen([sys.executable, "-c", code, a.marker + "-grandchild", a.dir])
    open(os.path.join(a.dir, "grandchild.pid"), "w").write(str(g.pid))

def _chatter():
    n = 0
    while True:
        # real-clock: Send periodic server traffic during the independent idle clock check.
        time.sleep(a.ping_every)
        n += 1
        send({"jsonrpc": "2.0", "id": "srv-ping-%d" % n, "method": "ping"})
        send({"jsonrpc": "2.0", "method": "notifications/message", "params": {"level": "info", "data": "keep-alive %d" % n}})


TOOLS = {"a": ["echo", "slow", "roots"], "b": ["echo", "slow", "roots", "extra"]}[a.toolset]
out_lock = threading.Lock()
waiting = {}


def send(obj):
    with out_lock:
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()


def tool_def(n):
    return {"name": n, "description": "fake %s" % n, "inputSchema": {"type": "object", "properties": {}}}


def handle(msg):
    m, rid, p = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if m == "initialize" and a.fail_initialize:
        send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32603, "message": "fake_server cannot initialize"}})
    elif m == "initialize":
        caps = {"tools": {"listChanged": True}}
        if a.resources:
            caps["resources"] = {}
        if a.prompts:
            caps["prompts"] = {"listChanged": True}
        send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": p.get("protocolVersion", "2025-11-25"),
              "capabilities": caps, "serverInfo": {"name": a.name, "version": "1.0"}, "instructions": "fake server"}})
    elif m == "tools/list":
        send({"jsonrpc": "2.0", "id": rid, "result": {"tools": [tool_def(n) for n in TOOLS]}})
    elif m == "ping":
        send({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif m == "prompts/list" and a.prompts:
        send({"jsonrpc": "2.0", "id": rid, "result": {"prompts": [{"name": "real-prompt", "description": "from the real server"}]}})
    elif m == "resources/read":
        send({"jsonrpc": "2.0", "id": rid, "result": {"contents": [{"uri": p.get("uri"), "text": "resource-text"}]}})
    elif m == "tools/call":
        n, args = p.get("name"), p.get("arguments") or {}
        if n == "echo":
            text = "echo:" + str(args.get("text", ""))
        elif n == "slow":
            open(os.path.join(a.dir, "slow.started"), "w").write("1")  # tells the test the call has reached the server
            if args.get("until"):  # a call that lasts until the test says so (a file appears), not for a time
                while not os.path.exists(args["until"]):
                    time.sleep(0.02)
            else:
                # real-clock: The live Pi proof keeps an unanswered call active beyond the idle limit.
                time.sleep(float(args.get("seconds", 1)))
            if args.get("noreply"):
                open(os.path.join(a.dir, "slow.noreply"), "w").close()
                return  # does the work, then never answers (a cancelled call on a server such as rea)
            text = "slow-done"
        elif n == "hang":
            # does the work, then never answers (like a server that drops the reply of a cancelled call); <dir>/hang.started and
            # <dir>/hang.done say when it has begun and when its work is over
            open(os.path.join(a.dir, "hang.started"), "w").write("1")
            open(os.path.join(a.dir, "hang.done"), "w").write("1")
            return
        elif n == "roots":
            ev = threading.Event()
            waiting["srv-1"] = [ev, None]
            send({"jsonrpc": "2.0", "id": "srv-1", "method": "roots/list"})
            ev.wait(10)
            text = "roots:" + json.dumps((waiting["srv-1"][1] or {}).get("roots"))
        else:
            return send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": "unknown tool " + str(n)}})
        send({"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": text}]}})
    elif rid is not None:
        send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "method not found"}})


if a.ping_every:
    threading.Thread(target=_chatter, daemon=True).start()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    if "method" not in msg and str(msg.get("id", "")).startswith("srv-ping-"):
        continue
    if "method" not in msg and msg.get("id") in waiting:
        waiting[msg["id"]][1] = msg.get("result")
        waiting[msg["id"]][0].set()
        continue
    if "method" in msg and "id" not in msg:
        continue
    threading.Thread(target=handle, args=(msg,), daemon=True).start()
if a.hold_on_eof:
    while True:
        os.read(wake_r, 1)  # one byte per signal: the signal's handler has run (or runs now) by the time this returns; then block again
