"""Black-box test for dot_local/bin/executable_agent-report, the one way an unattended agent reports a problem and keeps working: it appends one JSON line to the
report log. Every run uses a scratch HOME, a scratch bin holding the command and agent-refuse (the failure route), and scratch logs. Nothing reaches the real logs.

    python3 tests/agent-report/test_agent_report.py -v
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REPORT = ROOT / "dot_local/bin/executable_agent-report"
REFUSE = ROOT / "dot_local/bin/executable_agent-refuse"
TS = r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$"


class AgentReport(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="agent-report-test-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        (self.bin / "agent-report").symlink_to(REPORT)
        (self.bin / "agent-refuse").symlink_to(REFUSE)
        self.log = self.dir / "state" / "reports.jsonl"
        self.guard = self.dir / "state" / "guard.jsonl"

    def run_report(self, *args, log=None, session=None, extra=None):
        env = {"PATH": f"{self.bin}:{os.environ['PATH']}", "HOME": str(self.dir), "AGENT_HARNESS_GUARD_LOG": str(self.guard)}
        if log is not False:
            env["AGENT_HARNESS_REPORT_LOG"] = str(self.log if log is None else log)
        if session is not None:
            env["T3CODE_THREAD_ID"] = session
        env.update(extra or {})
        return subprocess.run(["agent-report", *args], env=env, capture_output=True, text=True, timeout=30)

    def lines(self, path=None):
        return [json.loads(line) for line in (path or self.log).read_text(encoding="utf-8").splitlines()]

    def test_one_call_writes_one_line_with_every_field(self):
        result = self.run_report("my-run", "implement", "builder", "the", "tool", "failed", session="thread:abc%3A1")
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        (record,) = self.lines()
        self.assertRegex(record.pop("ts"), TS)
        self.assertEqual(record, {"run": "my-run", "stage": "implement", "seat": "builder", "message": "the tool failed", "session": "thread:abc%3A1"})

    def test_no_session_is_null_and_two_calls_make_two_lines(self):
        self.run_report("r", "s", "lead", "one")
        self.run_report("r", "s", "lead", "two")
        rows = self.lines()
        self.assertEqual([r["message"] for r in rows], ["one", "two"])
        self.assertIn("session", rows[0])
        self.assertIsNone(rows[0]["session"])

    def test_quotes_backslash_newline_and_tab_keep_the_line_valid_json(self):
        message = 'say "hi" and a \\ backslash\nsecond line\twith a tab'
        self.assertEqual(self.run_report('r"un', "s", "scout", message).returncode, 0)
        (record,) = self.lines()
        self.assertEqual(record["message"], 'say "hi" and a \\ backslash second line with a tab')
        self.assertEqual(record["run"], 'r"un')
        self.assertEqual(len(self.log.read_text().splitlines()), 1)

    def test_the_log_path_falls_back_to_xdg_state_then_home(self):
        self.run_report("r", "s", "lead", "m", log=False, extra={"XDG_STATE_HOME": str(self.dir / "xdg")})
        self.assertEqual(self.lines(self.dir / "xdg/agent-harness/agent-reports.jsonl")[0]["message"], "m")
        self.run_report("r", "s", "lead", "home", log=False)
        self.assertEqual(self.lines(self.dir / ".local/state/agent-harness/agent-reports.jsonl")[0]["message"], "home")

    def test_an_unwritable_log_is_said_and_counted(self):
        blocker = self.dir / "blocker"
        blocker.write_text("a file, not a folder\n")
        result = self.run_report("r", "s", "lead", "m", log=blocker / "x.jsonl")
        self.assertEqual(result.returncode, 1)
        self.assertIn("agent-report: could not write", result.stderr)
        (row,) = self.lines(self.guard)
        self.assertEqual((row["tool"], row["rule"], row["exit"]), ("agent-report", "log-unwritable", 1))

    def test_a_short_call_is_refused_with_usage(self):
        result = self.run_report("r", "s", "lead")
        self.assertEqual(result.returncode, 2)
        self.assertIn("usage: agent-report RUN STAGE SEAT MESSAGE", result.stderr)
        (row,) = self.lines(self.guard)
        self.assertEqual((row["tool"], row["rule"], row["exit"]), ("agent-report", "usage", 2))
        self.assertFalse(self.log.exists())

    def test_the_off_switch_exits_zero_and_writes_nothing(self):
        off = self.dir / "xdg/agent-harness/agent-report.off"
        off.parent.mkdir(parents=True)
        off.write_text("")
        result = self.run_report("r", "s", "lead", "m", extra={"XDG_STATE_HOME": str(self.dir / "xdg")})
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertFalse(self.log.exists())

    def test_jq_can_filter_by_time(self):
        jq = shutil.which("jq")
        if not jq:
            self.skipTest("jq not installed")
        self.run_report("r", "s", "lead", "m")
        far_past = subprocess.run([jq, "-c", 'select(.ts >= "2000-01-01T00:00:00Z")', str(self.log)], capture_output=True, text=True)
        far_future = subprocess.run([jq, "-c", 'select(.ts >= "2999-01-01T00:00:00Z")', str(self.log)], capture_output=True, text=True)
        self.assertEqual(len(far_past.stdout.splitlines()), 1)
        self.assertEqual(far_future.stdout, "")
        iso = subprocess.run([jq, "-r", ".ts | fromdateiso8601 | type", str(self.log)], capture_output=True, text=True)
        self.assertEqual(iso.stdout.strip(), "number")


if __name__ == "__main__":
    unittest.main()
