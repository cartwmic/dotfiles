"""Persistent in-process helper for test_vouch_workflow.py: runs `vouch` (and its `check_verdict.py` child)
without paying Python startup on every call. Speaks JSON lines over two FIFOs passed on argv."""
import hashlib
import importlib.util
import io
import json
import os
import sys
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

# The two auditing scripts the workflow runs synchronously (`python3 -I check_verdict.py` / `repair_scope.py`): run in this process through the same
# logged() entry their own __main__ calls. Each file's bytes are hashed at load, so a changed file is never answered from this copy.
REPAIR_SCOPE_PATH = str((REPO / "dot_local/share/agent-harness/canonical/skills/auditing-obligations/scripts/repair_scope.py").resolve())
SCRIPTS = {   # file name -> (canonical path, logged() script name, logged() action)
    "check_verdict.py": (VERDICT_PATH, "check_verdict.py", "check-verdict"),
    "repair_scope.py": (REPAIR_SCOPE_PATH, "repair_scope.py", "repair-scope"),
}
LOADED_SHA = {name: hashlib.sha256(Path(spec[0]).read_bytes()).hexdigest() for name, spec in SCRIPTS.items()}


def _load_fresh(path, name):
    """A new module object for each call, so nothing a script sets at module level carries from one call to the next."""
    spec = importlib.util.spec_from_file_location(f"_{name[:-3]}_inproc", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _patched_run(self, argv):
    argv_list = list(argv)
    for i, tok in enumerate(argv_list):
        if os.path.basename(tok) == "check_verdict.py" and os.path.realpath(tok) == VERDICT_PATH:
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


def _run_script(req):
    """One call of a recognised script, in this process, with the caller's cwd, env and (empty) stdin. Anything this copy cannot stand in for
    (another file name or path, a changed file) answers {"fallback": true}: the caller then runs the real script."""
    script = os.path.realpath(os.path.join(req["cwd"], req["script"]))
    name = os.path.basename(script)
    if name not in SCRIPTS or script != SCRIPTS[name][0] or hashlib.sha256(Path(script).read_bytes()).hexdigest() != LOADED_SHA[name]:
        return {"fallback": True}
    _path, script_name, action = SCRIPTS[name]
    old_env, old_cwd = dict(os.environ), os.getcwd()
    old_in, old_out, old_err = sys.stdin, sys.stdout, sys.stderr
    out_buf, err_buf = io.StringIO(), io.StringIO()
    try:
        os.environ.clear()
        os.environ.update(req.get("env") or {})
        os.chdir(req["cwd"])
        sys.stdin, sys.stdout, sys.stderr = io.StringIO(""), out_buf, err_buf
        mod = _load_fresh(_path, name)   # loaded under the caller's env and cwd, as a real child would be
        try:
            rc = mod.logged(script_name, action, mod.cli, list(req["argv"]))
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) or exc.code is None else 1
        return {"status": int(rc or 0), "stdout": out_buf.getvalue(), "stderr": err_buf.getvalue()}
    finally:
        sys.stdin, sys.stdout, sys.stderr = old_in, old_out, old_err
        os.chdir(old_cwd)
        os.environ.clear()
        os.environ.update(old_env)


def _handle(req):
    if "script" in req:
        return _run_script(req)
    argv = list(req["argv"])
    env = req.get("env") or {}
    old_env = dict(os.environ)
    old_out, old_err = sys.stdout, sys.stderr
    out_buf, err_buf = io.StringIO(), io.StringIO()
    try:
        os.environ.clear()
        os.environ.update(env)
        sys.stdout, sys.stderr = out_buf, err_buf
        with mock.patch.object(vouch_disk.SubprocessRunner, "run", _patched_run):
            try:
                rc = vouch_cli.main(argv)
            except SystemExit as exc:
                rc = exc.code if isinstance(exc.code, int) else 1
        return {"status": int(rc or 0), "stdout": out_buf.getvalue(), "stderr": err_buf.getvalue()}
    finally:
        sys.stdout, sys.stderr = old_out, old_err
        os.environ.clear()
        os.environ.update(old_env)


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
