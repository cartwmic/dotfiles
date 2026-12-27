"""Launch real fixture commands without forking the Node worker's whole heap.

The single-threaded parent starts under python3 -IB. Only standard-library
imports are warm. No scenario's script, output or environment is reused.
"""
import base64
import importlib
import json
import multiprocessing
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

VOUCH = str(Path(__file__).resolve().parents[2] / "dot_local/bin/executable_vouch")


def run_script(req, stdin, stdout, stderr):
    # A fork inherits the launcher's request pipe even when sys.stdin is reset.
    os.dup2(stdin.fileno(), 0)
    sys.stdin = open(0, encoding="utf-8", closefd=False)
    os.dup2(stdout.fileno(), 1)
    os.dup2(stderr.fileno(), 2)
    os.chdir(req["cwd"])
    os.environ.clear()
    os.environ.update(req["env"])
    tempfile.tempdir = None
    sys.argv = req["argv"] if req["argv"][0] == VOUCH else req["argv"][2:]
    runpy.run_path(sys.argv[0], run_name="__main__")


def fork_script(req):
    # Each scenario owns a different temporary directory, even in one worker.
    modules = ("dataclasses", "typing", "datetime", "hashlib", "sqlite3") if req["argv"][0] == VOUCH else (
        "argparse", "datetime", "concurrent.futures.thread")
    if req.get("binary"):
        modules = ("sqlite3",)
    for name in modules:
        importlib.import_module(name)
    tmp = req["env"].get("TMPDIR")
    source = tempfile.TemporaryFile(dir=tmp) if req["input"] else open(os.devnull, "rb")
    with source, tempfile.TemporaryFile(dir=tmp) as out, tempfile.TemporaryFile(dir=tmp) as err:
        if req["input"]:
            source.write(req["input"].encode())
            source.seek(0)
        child = multiprocessing.get_context("fork").Process(target=run_script, args=(req, source, out, err))
        child.start()
        child.join(req["seconds"])
        if child.is_alive():
            child.kill()
            child.join()
            raise TimeoutError("workflow fixture script exceeded its deadline")
        out.seek(0)
        err.seek(0)
        return child.exitcode, out.read(), err.read()


def launch(req):
    argv = req["argv"]
    req["seconds"] = req["timeout"] / 1000 if req["timeout"] is not None else None
    if argv[0] in ("python3", VOUCH) and (not req["input"] or req.get("binary")) and "PATH" in req["env"]:
        python = shutil.which("python3", path=req["env"]["PATH"])
        script = VOUCH if argv[0] == VOUCH else argv[2]
        if python and os.path.samefile(python, sys.executable) and os.path.isfile(script) and (script != VOUCH or os.access(script, os.X_OK)):
            return fork_script(req)
    result = subprocess.run(argv, cwd=req["cwd"], env=req["env"], input=req["input"].encode(),
                            capture_output=True, timeout=req["seconds"])
    return result.returncode, result.stdout, result.stderr


if __name__ == "__main__":
    for line in sys.stdin.buffer:
        request = json.loads(line)
        code, stdout, stderr = launch(request)
        if request.get("binary"):
            stdout, stderr = base64.b64encode(stdout), base64.b64encode(stderr)
        print(json.dumps([code if code >= 0 else None, stdout.decode(errors="replace"),
                          stderr.decode(errors="replace")]), flush=True)
