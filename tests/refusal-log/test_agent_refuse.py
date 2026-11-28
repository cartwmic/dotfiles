"""Black-box test for dot_local/bin/executable_agent-refuse, the one way a dotfiles shell command refuses: it says the message, logs one line, exits with the code.

Every run uses a scratch HOME and a scratch guard log. Nothing reaches the real log.

    python3 -m unittest discover -s tests/refusal-log -p test_agent_refuse.py -v
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REFUSE = ROOT / "dot_local/bin/executable_agent-refuse"


class AgentRefuse(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="agent-refuse-test-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.log = self.dir / "state" / "guard.jsonl"

    def run_refuse(self, *args, log=None, session=None):
        env = {"PATH": os.environ["PATH"], "HOME": str(self.dir), "AGENT_HARNESS_GUARD_LOG": str(self.log if log is None else log)}
        if session is not None:
            env["T3CODE_THREAD_ID"] = session
        return subprocess.run(["sh", str(REFUSE), *args], env=env, capture_output=True, text=True, timeout=30)

    def lines(self):
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def test_writes_one_record_and_exits_with_the_code(self):
        result = self.run_refuse("pr-record", "script-missing", "2", "the script is missing:", "pull it", session="thread:abc%3A1")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stderr, "pr-record: the script is missing: pull it\n")
        self.assertEqual(result.stdout, "")
        (record,) = self.lines()
        ts = record.pop("ts")
        self.assertRegex(ts, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00$")
        self.assertEqual(record, {"action": "refuse", "rule": "script-missing", "tool": "pr-record", "cwd": None, "matched": None,
                                  "reason": "the script is missing: pull it", "exit": 2, "session": "thread:abc%3A1"})

    def test_the_code_is_the_one_given_and_each_run_adds_one_line(self):
        self.assertEqual(self.run_refuse("a", "r", "127", "m").returncode, 127)
        self.assertEqual(self.run_refuse("b", "r", "75", "m").returncode, 75)
        self.assertEqual([(r["tool"], r["exit"]) for r in self.lines()], [("a", 127), ("b", 75)])

    def test_no_session_is_null(self):
        env = {"PATH": os.environ["PATH"], "HOME": str(self.dir), "AGENT_HARNESS_GUARD_LOG": str(self.log)}  # the runner's own session variables are left out
        subprocess.run(["sh", str(REFUSE), "a", "r", "2", "m"], env=env, capture_output=True, text=True, timeout=30)
        self.assertIsNone(self.lines()[0]["session"])

    def test_message_with_quotes_and_newline_stays_valid_json(self):
        message = 'say "hi" and a \\ backslash\nsecond line\twith a tab'
        result = self.run_refuse("cmd", 'ru"le', "2", message)
        self.assertEqual(result.returncode, 2)
        (record,) = self.lines()
        self.assertEqual(record["reason"], 'say "hi" and a \\ backslash second line with a tab')
        self.assertEqual(record["rule"], 'ru"le')

    def test_unwritable_log_still_prints_and_exits(self):
        blocker = self.dir / "blocker"
        blocker.write_text("a file, not a folder\n")
        result = self.run_refuse("cmd", "rule", "75", "still said", log=blocker / "guard.jsonl")
        self.assertEqual(result.returncode, 75)
        self.assertEqual(result.stderr, "cmd: still said\n")

    def test_the_edges_of_the_code_range_are_accepted(self):
        for code in (1, 9, 10, 99, 100, 255):
            self.assertEqual(self.run_refuse("a", "r", str(code), "m").returncode, code)
        self.assertEqual([r["exit"] for r in self.lines()], [1, 9, 10, 99, 100, 255])

    def test_a_bad_call_is_refused_the_same_way(self):
        for args in ((), ("a", "b", "2"), ("a", "b", "two", "m"), ("a", "b", "", "m"), ("a", "b", "300", "m"), ("a", "b", "256", "m"), ("a", "b", "0", "m"),
                     ("a", "b", "007", "m"), ("a", "b", "99999999999999999999", "m")):
            self.log.unlink(missing_ok=True)
            result = self.run_refuse(*args)
            self.assertEqual(result.returncode, 2, args)
            self.assertIn("usage: agent-refuse COMMAND RULE CODE MESSAGE", result.stderr)
            (record,) = self.lines()
            self.assertEqual((record["tool"], record["rule"], record["exit"]), ("agent-refuse", "usage", 2))


if __name__ == "__main__":
    unittest.main()
