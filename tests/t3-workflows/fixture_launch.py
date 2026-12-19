"""Launch real fixture commands without forking the Node worker's whole heap.

The single-threaded parent starts under python3 -IB. Only standard-library
imports are warm. No scenario's script, output or environment is reused.
"""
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


def run_script(req, stdout, stderr):
    # A fork inherits the launcher's request pipe even when sys.stdin is reset.
    with open(os.devnull, "rb") as empty:
        os.dup2(empty.fileno(), 0)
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
    for name in modules:
        importlib.import_module(name)
    tmp = req["env"].get("TMPDIR")
    with tempfile.TemporaryFile(dir=tmp) as out, tempfile.TemporaryFile(dir=tmp) as err:
        child = multiprocessing.get_context("fork").Process(target=run_script, args=(req, out, err))
        child.start()
        child.join(req["timeout"] / 1000)
        if child.is_alive():
            child.kill()
            child.join()
            raise TimeoutError("workflow fixture script exceeded its deadline")
        out.seek(0)
        err.seek(0)
        return child.exitcode, out.read(), err.read()


def launch(req):
    argv = req["argv"]
    if argv[0] in ("python3", VOUCH) and not req["input"] and "PATH" in req["env"]:
        python = shutil.which("python3", path=req["env"]["PATH"])
        script = VOUCH if argv[0] == VOUCH else argv[2]
        if python and os.path.samefile(python, sys.executable) and os.path.isfile(script) and (script != VOUCH or os.access(script, os.X_OK)):
            return fork_script(req)
    result = subprocess.run(argv, cwd=req["cwd"], env=req["env"], input=req["input"].encode(),
                            capture_output=True, timeout=req["timeout"] / 1000)
    return result.returncode, result.stdout, result.stderr


if __name__ == "__main__":
    for line in sys.stdin.buffer:
        code, stdout, stderr = launch(json.loads(line))
        print(json.dumps([code if code >= 0 else None, stdout.decode(errors="replace"),
                          stderr.decode(errors="replace")]), flush=True)
