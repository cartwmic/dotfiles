"""Persistent in-process helper for test_vouch_workflow.py: runs `vouch` (and its `check_verdict.py` child)
without paying Python startup on every call. Speaks JSON lines over two FIFOs passed on argv."""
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


def _handle(req):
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
