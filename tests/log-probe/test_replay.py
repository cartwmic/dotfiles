"""Replay a fixture publication from the log alone, including a stale readback."""
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile
from time import monotonic_ns
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "dot_local/share/agent-harness/change"))
from actionlog import append_action, validate_action


def publish(folder, change_id, revision, *, overwrite=False):
    """A real write and readback. Inject the fault into the file, before observing it."""
    started = monotonic_ns()

    def emit(stage, outcome, **fields):
        append_action(dict(ts=datetime.now(timezone.utc).isoformat(), change_id=change_id,
                           action="publish", stage=stage, outcome=outcome, revision=revision,
                           duration_ms=(monotonic_ns() - started) / 1e6, **fields), folder / "actions.jsonl")

    head = folder / "head"
    emit("request", "started")
    head.write_text(revision)
    emit("write", "ok")
    if overwrite:
        head.write_text("old")
    actual = head.read_text()
    if actual != revision:
        emit("readback", "failed", fault="stale head", actual=actual)
        emit("result", "failed", message="Publication refused")
    else:
        emit("readback", "ok", actual=actual)
        emit("result", "ok", message="Published")


def replay(lines):
    traces, failures = {}, []
    runs = failed = 0
    for line in lines:
        row = json.loads(line)
        validate_action(row)
        if row["action"] != "publish":
            continue
        key, stage, outcome = row["change_id"], row["stage"], row["outcome"]
        traces.setdefault(key, []).append((stage, outcome, row["revision"], row.get("actual"), row.get("message")))
        if "fault" in row:
            failures.append((key, stage, row["fault"]))
        if stage == "result":
            runs += 1
            failed += outcome == "failed"
    return traces, failures, (runs, failed)


class Replay(unittest.TestCase):
    def check_log(self, lines):
        traces, faults, usage = replay(lines)
        self.assertEqual(usage, (2, 1))
        self.assertEqual(faults, [("second", "readback", "stale head")])
        self.assertEqual(traces, {
            "first": [("request", "started", "a", None, None), ("write", "ok", "a", None, None),
                      ("readback", "ok", "a", "a", None), ("result", "ok", "a", None, "Published")],
            "second": [("request", "started", "b", None, None), ("write", "ok", "b", None, None),
                       ("readback", "failed", "b", "old", None), ("result", "failed", "b", None, "Publication refused")],
        })

    def test_replay_and_negative_controls(self):
        with tempfile.TemporaryDirectory() as tmp:
            publish(Path(tmp), "first", "a")
            publish(Path(tmp), "second", "b", overwrite=True)
            lines = (Path(tmp) / "actions.jsonl").read_bytes().splitlines()
        self.check_log(lines)
        for problem, corrupted in {
            "misleading readback": [*lines[:-2], json.dumps(dict(json.loads(lines[-2]), actual="b")), lines[-1]],
            "wrong outcome": [*lines[:-1], json.dumps(dict(json.loads(lines[-1]), outcome="ok"))],
            "wrong fault": [*lines[:-2], json.dumps(dict(json.loads(lines[-2]), fault="timeout")), lines[-1]],
            "missing write": lines[:1] + lines[2:],
            "wrong count": lines + [lines[-1]],
        }.items():
            with self.subTest(problem=problem), self.assertRaises(AssertionError):
                self.check_log(corrupted)


if __name__ == "__main__":
    unittest.main()
