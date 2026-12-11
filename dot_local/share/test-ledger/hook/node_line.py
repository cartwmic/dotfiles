"""test-ledger's node line: runs one node's command, prints one summary line, writes the node-done sentinel, exits with the command's code.

Run on a cluster node by the command file test-ledger run writes (in the pod, from the tree folder):
    python3 .no-skip-hook/node_line.py -- sh -c '...'
Environment: NOSKIP_RUN_ID, NOSKIP_COMMIT, NOSKIP_NODE (set by the command file); the row folder is NOSKIP_OUT, or KGATE_OUT
(the pod's /out) when NOSKIP_OUT is unset.

It prints (always, also when the command fails):
    test-ledger-node: run_id= commit= node= ran= passed= failed= skipped= wall_s= ended_early=
ran counts every row (an unrecorded row too); passed, failed and skipped count their own results; ended_early counts the row
files whose process died part-way (ledger.read_job_rows). An ended-early file is not refused: the node's exit is the command's
exit, passed on, and the gate fails the run on the verdict. It counts the Python rows
(py-*.jsonl) and the JS rows (js-*.start with their junit xml, hook/jswrap.py), read by ledger.read_job_rows.
Then it writes <out>/test-results/node-done.json = {"run_id", "node", "exit"} atomically, as its last act. The host reads
that file to know the node finished; kgate's own exit code does not say so (the suite's exit code is passed on too).
"""
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)  # the pod: ledger.py is copied beside this file
sys.path.insert(0, os.path.join(HERE, ".."))  # the repo and the install: ledger.py is one folder up
import ledger  # noqa: E402

UNREADABLE = 70  # EX_SOFTWARE: the node ran, but its row files cannot be read


def row_folder():
    return os.path.join(os.environ.get("NOSKIP_OUT") or os.environ.get("KGATE_OUT") or "/out", "test-results")


def count_rows(folder):
    """(ran, passed, failed, skipped, ended_early) over this job's rows: the Python row files and the JS rows (ledger.read_job_rows)."""
    rows = ledger.read_job_rows(folder)
    results = [row["result"] for row in rows]
    return len(results), results.count("passed"), results.count("failed"), results.count("skipped"), len(rows.ended_early)


def write_atomic(path, doc):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, sort_keys=True)
    os.replace(tmp, path)


def main(argv):
    if argv[:1] != ["--"] or len(argv) < 2:
        print("usage: node_line.py -- CMD [ARGS...]", file=sys.stderr)
        return 64
    run_id = os.environ.get("NOSKIP_RUN_ID", "")
    node = os.environ.get("NOSKIP_NODE", "")
    commit = os.environ.get("NOSKIP_COMMIT", "")
    folder = row_folder()
    os.makedirs(folder, exist_ok=True)
    started = time.monotonic()
    child = subprocess.run(argv[1:])
    wall = time.monotonic() - started
    code = child.returncode
    try:
        ran, passed, failed, skipped, ended = count_rows(folder)
    except ledger.Refused as err:   # a row file that does not parse fails the node: its rows cannot be trusted
        print("test-ledger-node: rows unreadable: %s" % err, file=sys.stderr)
        ran = passed = failed = skipped = ended = 0
        code = code or UNREADABLE
    print("test-ledger-node: run_id=%s commit=%s node=%s ran=%d passed=%d failed=%d skipped=%d wall_s=%.1f ended_early=%d" % (
        run_id, commit, node, ran, passed, failed, skipped, wall, ended), flush=True)
    write_atomic(os.path.join(folder, "node-done.json"), {"run_id": run_id, "node": node, "exit": code})
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
