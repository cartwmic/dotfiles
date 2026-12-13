"""Codex builder Stop (AGENT-41 run 4, Slice 4, amended.md line 133): `seat_stop.py --harness codex`.

The stream shape is the one the removed diagnostic probe recorded (its Stop branch, historical evidence): a refusal is exit 2 with the reason on stderr and
nothing on stdout; a stop that stands is exit 0 and silent. The payload's hook_event_name must be Stop, and stop_hook_active is passed to the
hook as a bool. Only the builder has a codex rule. T3_SEAT and COORDINATOR_SEAT must both be set and name the same seat.

The guard log gets one record per decision with a fixed code and counts only. The hook's reason carries raw job commands, so it is shown on
stderr and never logged. A hook fault allows the stop and is logged as its own record kind, stop_fault, never as a stop.

Each test runs seat_stop.py as Codex runs it, from a scratch copy of the seats folder with a stub hook. The stub stands in for
stop_running_jobs.py: a marker file says whether a child is running, another makes the hook fault, and it writes the stop_hook_active
it received. Real child detection is not exercised here; the isolated-T3 proof is open.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SEATS = REPO / "dot_local/share/agent-harness/seats"
SENTINEL = "SENTINEL-RAW-JOB-COMMAND"
RUN_REASON = "a job is still running: " + SENTINEL

STUB = """import json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
root = os.path.dirname(here)
body = json.load(sys.stdin)
with open(os.path.join(root, "active.txt"), "w", encoding="utf-8") as record:
    record.write(json.dumps(body.get("stop_hook_active")))
if os.path.exists(os.path.join(root, "fault-hook")):
    raise SystemExit(1)
if os.path.exists(os.path.join(root, "running-child")):
    sys.stderr.write("a job is still running: SENTINEL-RAW-JOB-COMMAND\\n")
    raise SystemExit(2)
raise SystemExit(0)
"""


class CodexStop(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.seats = self.root / "share/agent-harness/seats"
        shutil.copytree(SEATS, self.seats)
        hooks = self.root / "share/agent-harness/hooks"
        hooks.mkdir(parents=True)
        (hooks / "stop_running_jobs.py").write_text(STUB, encoding="utf-8")
        self.stub_dir = self.root / "share/agent-harness"
        self.log = self.root / "guard.jsonl"

    def run_stop(self, coordinator="builder", t3="builder", payload=None):
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "SEAT_GUARD_LOG": str(self.log)}
        if coordinator is not None:
            env["COORDINATOR_SEAT"] = coordinator
        if t3 is not None:
            env["T3_SEAT"] = t3
        body = payload if payload is not None else {"hook_event_name": "Stop", "stop_hook_active": False, "last_assistant_message": "done"}
        proc = subprocess.run([sys.executable, "-I", str(self.seats / "seat_stop.py"), "--harness", "codex"], input=json.dumps(body),
                              capture_output=True, text=True, env=env, timeout=120)
        return proc.returncode, proc.stdout, proc.stderr

    def records(self, kind):
        if not self.log.exists():
            return []
        parsed = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]
        return [record for record in parsed if record.get("kind") == kind]

    def running_child(self):
        (self.stub_dir / "running-child").write_text("", encoding="utf-8")

    def test_a_running_child_blocks_the_builders_stop_on_stderr(self):
        self.running_child()
        code, out, err = self.run_stop()
        self.assertEqual((code, out), (2, ""), err)
        self.assertEqual(err, RUN_REASON + "\n")

    def test_a_completed_child_lets_the_builders_stop_stand_silently(self):
        code, out, err = self.run_stop()
        self.assertEqual((code, out, err), (0, "", ""))

    def test_a_block_is_logged_as_a_stop_with_a_fixed_code_and_counts(self):
        self.running_child()
        self.run_stop()
        record = self.records("stop")[-1]
        self.assertEqual((record["harness"], record["outcome"], record["resolved_seat"]), ("codex", "refuse", "builder"))
        self.assertEqual((record["reason"], record["count"]), ("running_jobs", 1))

    def test_the_raw_job_text_never_reaches_the_guard_log(self):
        self.running_child()
        self.run_stop()
        self.assertNotIn(SENTINEL, self.log.read_text(encoding="utf-8"))

    def test_a_stop_that_stands_is_logged_as_a_stop(self):
        self.run_stop()
        record = self.records("stop")[-1]
        self.assertEqual((record["outcome"], record["reason"]), ("allow", "turn_end_stands"))

    def test_a_hook_fault_allows_the_stop_and_is_logged_as_a_stop_fault(self):
        self.running_child()
        (self.stub_dir / "fault-hook").write_text("", encoding="utf-8")
        code, out, err = self.run_stop()
        self.assertEqual((code, out, err), (0, "", ""))
        self.assertEqual(self.records("stop"), [])
        fault = self.records("stop_fault")[-1]
        self.assertEqual((fault["outcome"], fault["reason"]), ("allow", "hook_exit_1"))

    def test_a_missing_hook_is_logged_as_a_stop_fault(self):
        self.running_child()
        (self.stub_dir / "hooks/stop_running_jobs.py").unlink()
        code, out, err = self.run_stop()
        self.assertEqual((code, out, err), (0, "", ""))
        self.assertEqual(self.records("stop_fault")[-1]["reason"], "hook_missing")

    def test_the_lead_has_no_codex_stop_rule(self):
        self.running_child()
        code, out, err = self.run_stop(coordinator="lead", t3="lead")
        self.assertEqual((code, out, err), (0, "", ""))
        self.assertEqual(self.records("stop")[-1]["reason"], "not_builder")

    def test_a_seat_variable_mismatch_allows_the_stop(self):
        self.running_child()
        code, out, err = self.run_stop(coordinator="builder", t3="lead")
        self.assertEqual((code, out, err), (0, "", ""))
        self.assertEqual(self.records("stop")[-1]["reason"], "seat_mismatch")

    def test_a_missing_t3_seat_allows_the_stop(self):
        self.running_child()
        code, out, err = self.run_stop(t3=None)
        self.assertEqual((code, out, err), (0, "", ""))
        self.assertEqual(self.records("stop")[-1]["reason"], "seat_missing")

    def test_an_unknown_seat_allows_the_stop(self):
        self.running_child()
        code, out, err = self.run_stop(coordinator="nobody", t3="nobody")
        self.assertEqual((code, out, err), (0, "", ""))
        self.assertEqual(self.records("stop")[-1]["reason"], "unknown_seat")

    def test_a_non_stop_event_is_allowed_without_running_the_hook(self):
        self.running_child()
        code, out, err = self.run_stop(payload={"hook_event_name": "PreToolUse", "stop_hook_active": False})
        self.assertEqual((code, out, err), (0, "", ""))
        self.assertEqual(self.records("stop")[-1]["reason"], "not_stop_event")
        self.assertFalse((self.stub_dir / "active.txt").exists())

    def test_the_active_flag_reaches_the_hook_as_a_bool(self):
        self.run_stop(payload={"hook_event_name": "Stop", "stop_hook_active": True})
        self.assertEqual((self.stub_dir / "active.txt").read_text(encoding="utf-8"), "true")
        self.run_stop(payload={"hook_event_name": "Stop"})
        self.assertEqual((self.stub_dir / "active.txt").read_text(encoding="utf-8"), "false")

    def test_the_stop_log_names_no_message_text(self):
        self.running_child()
        self.run_stop(payload={"hook_event_name": "Stop", "stop_hook_active": False, "last_assistant_message": "secret-body-text"})
        self.assertNotIn("secret-body-text", self.log.read_text(encoding="utf-8"))

    def test_the_claude_builder_route_is_unchanged(self):
        self.running_child()
        code = subprocess.run([sys.executable, "-I", str(self.seats / "seat_stop.py"), "--harness", "claude"], input="{}",
                              capture_output=True, text=True, env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                                                                   "COORDINATOR_SEAT": "builder", "SEAT_GUARD_LOG": str(self.log)},
                              timeout=120)
        self.assertEqual(code.returncode, 2, code.stderr)
        self.assertIn("still running", code.stderr)
        self.assertEqual(code.stdout, "")


if __name__ == "__main__":
    unittest.main()
