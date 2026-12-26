"""Run the t3-workflows test scenarios in one node process instead of one per scenario.

Each scenario is a JavaScript script written to run as `node -e SRC ARGS`. Starting node for every scenario costs the process start and the stripping of
the workflow files' types each time (about a quarter of a CPU second a start, in about thirty scenarios). `run_node` keeps one worker (node_worker.js) for
the Python process and sends it each scenario over a pipe; the answer has the shape `subprocess.run` gave: a return code, stdout and stderr. A test
still builds its own scenario and asserts its own answer.

    T3_WF_NODE_ISOLATED=1   start a fresh node for each scenario, as before (the way back; the contract test compares the two)

Call `close()` from `tearDownModule`: it ends the worker and waits for it, so the worker's CPU is counted in the run that used it.
"""
import atexit
import json
import os
import select
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

WORKER = Path(__file__).resolve().parent / "node_worker.js"
_state = {"pid": None, "proc": None, "req": None, "resp": None, "err": None, "buf": b""}


def isolated():
    return os.environ.get("T3_WF_NODE_ISOLATED") == "1"


def _node():
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node not installed")
    return node


def _start():
    node = _node()
    req_r, req_w = os.pipe()
    resp_r, resp_w = os.pipe()
    err = tempfile.TemporaryFile()
    proc = subprocess.Popen([node, str(WORKER), str(req_r), str(resp_w)], pass_fds=(req_r, resp_w),
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err)
    os.close(req_r)
    os.close(resp_w)
    _state.update(pid=os.getpid(), proc=proc, req=req_w, resp=resp_r, err=err, buf=b"")


def _stderr():
    f = _state["err"]
    f.seek(0)
    return f.read().decode("utf-8", "replace")


def _stop(wait=10):
    """End the worker if this process started it: closing its request pipe ends it; then wait for it so its CPU is reaped here."""
    proc, pid = _state["proc"], _state["pid"]
    if proc is None:
        return
    for key in ("req", "resp"):
        try:
            os.close(_state[key])
        except OSError:
            pass
    if pid == os.getpid():
        try:
            proc.wait(timeout=wait)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    if _state["err"]:
        _state["err"].close()
    _state.update(pid=None, proc=None, req=None, resp=None, err=None, buf=b"")


def close():
    _stop()


atexit.register(close)


def _ask(request, timeout):
    if _state["proc"] is not None and (_state["pid"] != os.getpid() or _state["proc"].poll() is not None):
        _stop(wait=0)   # a dead worker, or a forked copy of a parent's: close our end of its pipes, never wait for it or end it
    if _state["proc"] is None:
        _start()
    os.write(_state["req"], (json.dumps(request) + "\n").encode())
    deadline = time.monotonic() + timeout
    # safety-deadline: fail if the worker never returns a complete line
    while b"\n" not in _state["buf"]:
        left = deadline - time.monotonic()
        if left <= 0:
            err = _stderr()
            _kill()
            raise subprocess.TimeoutExpired("node worker", timeout, stderr=err)
        if not select.select([_state["resp"]], [], [], left)[0]:
            continue
        chunk = os.read(_state["resp"], 1 << 20)
        if not chunk:
            err = _stderr()
            _kill()
            return subprocess.CompletedProcess(["node worker"], 1, "", f"the node worker died:\n{err}")
        _state["buf"] += chunk
    line, _, _state["buf"] = _state["buf"].partition(b"\n")
    answer = json.loads(line)
    return subprocess.CompletedProcess(["node worker"], answer["rc"], answer["stdout"], answer["stderr"])


def _kill():
    proc = _state["proc"]
    if proc is not None and _state["pid"] == os.getpid():
        proc.kill()
    _stop(wait=10)


def run_node(src, argv, timeout, env=None):
    """Run `node -e src *argv` (with the environment variables in `env` added) and return a CompletedProcess of the text it printed.
    Raises subprocess.TimeoutExpired when it runs past `timeout` seconds."""
    if isolated():
        return subprocess.run([_node(), "-e", src, *argv], capture_output=True, text=True, timeout=timeout, env={**os.environ, **(env or {})})
    return _ask({"src": src, "argv": list(argv), "env": {**os.environ, **(env or {})}}, timeout)
