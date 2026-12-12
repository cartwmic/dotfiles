"""Persistent in-process helper for test_vouch_workflow.py: runs `vouch` (and its `check_verdict.py` child)
without paying Python startup on every call. Speaks JSON lines over two FIFOs passed on argv."""
import importlib.util
import io
import json
import os
import sys
import traceback
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "dot_local/share/vouch"))
VERDICT_PATH = str((REPO / "dot_local/share/agent-harness/canonical/skills/auditing-obligations/scripts/check_verdict.py").resolve())

from vouch import vouch_cli, vouch_disk  # noqa: E402

_spec = importlib.util.spec_from_file_location("_check_verdict_inproc", VERDICT_PATH)
_verdict_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_verdict_mod)
_REAL_RUN = vouch_disk.SubprocessRunner.run
_COPIES = {}   # a folder -> whether it is a copy of the scripts folder in which only repair_scope.py may differ


def _is_verdict(tok):
    """True for the real check_verdict.py and for the one in a test's copy of its folder (broken_scripts in test_vouch_workflow.py swaps repair_scope.py in a copy): the same bytes,
    the same imports, so the same answer. A copy that differs in any other script is started for real."""
    path = os.path.realpath(tok)
    if path == VERDICT_PATH:
        return True
    here, real = os.path.dirname(path), os.path.dirname(VERDICT_PATH)
    if here not in _COPIES:
        try:
            _COPIES[here] = os.path.basename(path) == "check_verdict.py" and sorted(os.listdir(here)) == sorted(os.listdir(real)) and all(
                Path(here, n).read_bytes() == Path(real, n).read_bytes() for n in os.listdir(real) if n != "repair_scope.py" and os.path.isfile(os.path.join(real, n)))
        except OSError:
            _COPIES[here] = False
    return _COPIES[here]


def _patched_run(self, argv):
    argv_list = list(argv)
    for i, tok in enumerate(argv_list):
        if os.path.basename(tok) == "check_verdict.py" and _is_verdict(tok):
            buf = io.StringIO()
            old_out, old_err = sys.stdout, sys.stderr
            try:
                sys.stdout = buf
                sys.stderr = buf
                try:
                    rc = _verdict_mod.logged("check_verdict.py", "check-verdict", _verdict_mod.cli, argv_list[i + 1:])
                except SystemExit as exc:
                    rc = exc.code if isinstance(exc.code, int) else 1
            finally:
                sys.stdout, sys.stderr = old_out, old_err
            data = buf.getvalue().encode("utf-8", "replace")
            cut = max(0, len(data) - vouch_disk.OUTPUT_LIMIT)
            kept = data[-vouch_disk.OUTPUT_LIMIT:] if cut else data
            return vouch_disk.RunResult(int(rc or 0), kept.decode("utf-8", "replace"), cut)
    return _REAL_RUN(self, argv)


_CODE = {}   # (path, mtime, size) -> the compiled script: a start of the interpreter would compile it every time; here once
_ENV = dict(os.environ)   # what os.environ holds now, to change only the difference on the next request (clearing and refilling it for every request costs more than the work)


def _set_env(want):
    for k in [k for k in _ENV if k not in want]:
        del os.environ[k]
    for k, v in want.items():
        if _ENV.get(k) != v:
            os.environ[k] = v
    _ENV.clear()
    _ENV.update(os.environ)   # code that ran may have set variables of its own: the mirror follows what is really there


def _code_of(script):
    st = os.stat(script)
    key = (script, st.st_mtime_ns, st.st_size)
    if key not in _CODE:
        with open(script, "rb") as f:
            _CODE[key] = compile(f.read(), script, "exec")
    return _CODE[key]


def _run_script(req):
    """Run `python3 -I SCRIPT ARGS` in this process: runpy runs the file as __main__ (a fresh namespace each time, the way a new interpreter would),
    with its argv, environment and working folder; what the script printed and its exit code come back as a process would have given them."""
    script, argv = req["script"], list(req["argv"])
    old_argv, old_path, old_cwd = sys.argv, list(sys.path), os.getcwd()
    old_env, old_out, old_err = dict(os.environ), sys.stdout, sys.stderr
    out_buf, err_buf = io.StringIO(), io.StringIO()
    rc = 0
    try:
        _set_env(req.get("env") or {})
        if req.get("cwd"):
            os.chdir(req["cwd"])
        sys.argv = [script, *argv]
        sys.stdout, sys.stderr = out_buf, err_buf
        try:
            exec(_code_of(script), {"__name__": "__main__", "__file__": script, "__doc__": None, "__package__": None, "__spec__": None})
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 0 if exc.code is None else 1
            if isinstance(exc.code, str):
                err_buf.write(exc.code + "\n")
        except BaseException:   # what an interpreter does with an uncaught error: the traceback on stderr, exit 1
            traceback.print_exc(file=err_buf)
            rc = 1
    finally:
        sys.stdout, sys.stderr, sys.argv, sys.path[:] = old_out, old_err, old_argv, old_path
        os.chdir(old_cwd)
        _set_env(old_env)
    return {"status": int(rc), "stdout": out_buf.getvalue(), "stderr": err_buf.getvalue()}


def _handle(req):
    if "script" in req:
        return _run_script(req)
    argv = list(req["argv"])
    env = req.get("env") or {}
    old_env = dict(os.environ)
    old_out, old_err = sys.stdout, sys.stderr
    out_buf, err_buf = io.StringIO(), io.StringIO()
    try:
        _set_env(env)
        sys.stdout, sys.stderr = out_buf, err_buf
        with mock.patch.object(vouch_disk.SubprocessRunner, "run", _patched_run):
            try:
                rc = vouch_cli.main(argv)
            except SystemExit as exc:
                rc = exc.code if isinstance(exc.code, int) else 1
        return {"status": int(rc or 0), "stdout": out_buf.getvalue(), "stderr": err_buf.getvalue()}
    finally:
        sys.stdout, sys.stderr = old_out, old_err
        _set_env(old_env)


def main():
    req_fifo, resp_fifo = sys.argv[1], sys.argv[2]
    req_fd = os.open(req_fifo, os.O_RDWR)
    resp_fd = os.open(resp_fifo, os.O_RDWR)
    with os.fdopen(req_fd, "r", encoding="utf-8", buffering=1) as fin, os.fdopen(resp_fd, "w", encoding="utf-8", buffering=1) as fout:
        for line in fin:
            line = line.strip()
            if not line:
                continue
            if line == "__QUIT__":
                break
            try:
                ans = _handle(json.loads(line))
            except Exception as exc:
                ans = {"status": 1, "stdout": "", "stderr": f"vouch_helper: {exc}\n"}
            fout.write(json.dumps(ans) + "\n")
            fout.flush()


if __name__ == "__main__":
    main()
