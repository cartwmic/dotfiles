"""Shared by the tests of running-a-design-trial. Import it first: it points HOME and XDG_STATE_HOME at a scratch folder, so no run touches the real logs.

Everything here is made up: the pages are tiny and the browser is a stand-in that speaks just enough of the DevTools pipe.
"""
import atexit
import base64
import json
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import inproc  # noqa: E402

REAL_HOME = os.environ.get("HOME", "")
SCRATCH = tempfile.mkdtemp(prefix="design-trial-skill-test-")
STATE = os.path.join(SCRATCH, "state")
os.environ["HOME"] = SCRATCH
os.environ["XDG_STATE_HOME"] = STATE
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
sys.dont_write_bytecode = True
atexit.register(shutil.rmtree, SCRATCH, True)

SKILL = Path(__file__).resolve().parents[2] / "dot_local/share/agent-harness/canonical/skills/running-a-design-trial"
SCRIPTS = SKILL / "scripts"
LOG = Path(STATE) / "running-a-design-trial" / "log.jsonl"

PNG = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"fake").decode()

FAKE_BROWSER = '''#!{python}
import base64, json, os, sys
if os.environ.get("FAKE_NEEDS_NO_SANDBOX") and "--no-sandbox" not in sys.argv:
    sys.stderr.write("FATAL: No usable sandbox!\\n")
    sys.exit(133)
log = open(os.environ["FAKE_LOG"], "a")
log.write(json.dumps({{"argv": sys.argv[1:]}}) + "\\n")
inp, out = os.fdopen(3, "rb"), os.fdopen(4, "wb", buffering=0)
width = 0
network = False
loaded = False
def send(obj):
    out.write(json.dumps(obj).encode() + b"\\0")
buf = b""
while True:
    chunk = os.read(3, 65536)
    if not chunk:
        break
    buf += chunk
    while b"\\0" in buf:
        raw, buf = buf.split(b"\\0", 1)
        msg = json.loads(raw)
        method, params, mid = msg["method"], msg.get("params", {{}}), msg["id"]
        log.write(json.dumps({{"method": method, "params": params}}) + "\\n")
        log.flush()
        result = {{}}
        if method == "Target.createTarget":
            result = {{"targetId": "T1"}}
        elif method == "Target.attachToTarget":
            result = {{"sessionId": "S1"}}
        elif method == "Emulation.setDeviceMetricsOverride":
            width = params["width"]
        elif method == "Runtime.evaluate":
            result = {{"result": {{"value": int(os.environ.get("FAKE_SCROLL_WIDTH") or width)}}}}
        elif method == "Page.captureScreenshot":
            result = {{"data": "{png}"}}
        if method == "Page.navigate" and network:
            if params["url"].startswith("data:") and loaded:
                for asked in [u for u in os.environ.get("FAKE_LEAVE", "").split(",") if u]:
                    send({{"method": "Network.requestWillBeSent", "sessionId": "S1", "params": {{"request": {{"url": asked}}}}}})
            loaded = not params["url"].startswith("data:")
        if method == "Emulation.setDeviceMetricsOverride" and loaded:
            for asked in [u for u in os.environ.get("FAKE_LATE", "").split(",") if u]:
                send({{"method": "Network.requestWillBeSent", "sessionId": "S1", "params": {{"request": {{"url": asked}}}}}})
        if method == "Target.setAutoAttach" and msg.get("sessionId") == "K1":
            send({{"id": mid, "error": {{"message": "'Target.setAutoAttach' wasn't found"}}}})
        else:
            send({{"id": mid, "result": result}})
        if method == "Network.enable":
            network = True
        if method == "Network.enable" and msg.get("sessionId") == "W1":
            for asked in [u for u in os.environ.get("FAKE_WORKER_REQUESTS", "").split(",") if u]:
                send({{"method": "Network.requestWillBeSent", "sessionId": "W1", "params": {{"request": {{"url": asked}}}}}})
        if method == "Page.navigate" and network:
            hangs = "hang" in params["url"]
            asks = os.environ.get("FAKE_HANG_REQUESTS" if hangs else "FAKE_REQUESTS", "")
            for asked in [params["url"], "data:text/plain,x"] + [u for u in asks.split(",") if u]:
                send({{"method": "Network.requestWillBeSent", "sessionId": "S1", "params": {{"request": {{"url": asked}}}}}})
            if os.environ.get("FAKE_WORKLET"):
                send({{"method": "Target.attachedToTarget", "params": {{"sessionId": "K1", "targetInfo": {{"type": "worklet"}}, "waitingForDebugger": True}}}})
            if os.environ.get("FAKE_WORKER_REQUESTS"):
                send({{"method": "Target.attachedToTarget", "params": {{"sessionId": "W1", "targetInfo": {{"type": "worker"}}, "waitingForDebugger": True}}}})
            if not hangs:
                send({{"method": "Page.loadEventFired", "sessionId": "S1", "params": {{}}}})
'''


PYCACHE = os.path.join(tempfile.gettempdir(), "design-trial-pycache")   # used when the environment names no bytecode cache


def run(script, *args, env=None, cwd=None):
    """A skill script through tests/support/inproc.py: each script is started for real the first time a run uses it, and later runs of it call the same
    file in this process. The real start is `python script`, not `python -I`: -I ignores PYTHONPYCACHEPREFIX, so every start compiled the modules it
    imports again. Its imports now come from the bytecode cache. The browser shoot.py starts is a real process in both cases, so its pipes and timeout
    are still exercised."""
    wanted = {**os.environ, **(env or {})}
    wanted.pop("PYTHONDONTWRITEBYTECODE", None)   # set at the top of this file for the test process; the scripts' imports may be cached
    wanted.setdefault("PYTHONPYCACHEPREFIX", PYCACHE)
    return inproc.run(SCRIPTS / script, *args, env=wanted, cwd=cwd, timeout=120, isolated=False)


def require_browser(test):
    """A real-browser test never skips: where no headless browser is found it fails (design-principles §12, fail closed). The kgate image carries Chromium; the GitHub runners have Chrome."""
    found = run("shoot.py", "--find", env={"HOME": REAL_HOME})
    test.assertEqual(found.returncode, 0, "no headless browser on this machine, and a real-browser test does not skip. Install one, or run this in the kgate image (kgate.toml).\n" + found.stderr)


def log_lines():
    return [json.loads(l) for l in LOG.read_text().splitlines()] if LOG.exists() else []


def scratch_dir():
    return Path(tempfile.mkdtemp(dir=SCRATCH))


def fake_browser(folder):
    path = Path(folder) / "fake-browser"
    path.write_text(FAKE_BROWSER.format(python=sys.executable, png=PNG), encoding="utf-8")
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
    return path


def fake_calls(log_path):
    return [json.loads(l) for l in Path(log_path).read_text().splitlines()]
