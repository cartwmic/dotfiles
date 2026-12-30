# Tests for round-mode choice (choose), separate observed job receipts (record-job),
# assignment-vs-job reporting (report), and entry points in SKILL.md and change brief.
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SKILL_DIR = ROOT / "dot_local/share/agent-harness/canonical/skills/hill-climb"
SCRIPTS = SKILL_DIR / "scripts"
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("climb_round_choice", SCRIPTS / "executable_climb.py")
climb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(climb)


def git(*args):
    subprocess.run(["git", *args], check=True, capture_output=True)


class RoundChoiceTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        previous_home = os.environ.get("HILL_CLIMB_HOME")
        os.environ["HILL_CLIMB_HOME"] = str(self.tmp)
        self.addCleanup(
            lambda: os.environ.pop("HILL_CLIMB_HOME", None)
            if previous_home is None else os.environ.__setitem__("HILL_CLIMB_HOME", previous_home)
        )
        previous = Path.cwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, previous)
        git("init", "-q", "-b", "main")
        git("config", "user.email", "test@example.com")
        git("config", "user.name", "Test")
        Path("value.txt").write_text("10\n")
        Path("check.sh").write_text("cat value.txt\n")
        git("add", ".")
        git("commit", "-q", "-m", "start")

    def run_climb(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = climb.main(list(args))
        return code, out.getvalue() + err.getvalue()

    def init_with_measured_seconds(self, seconds):
        code, output = self.run_climb(
            "init", "speed", "--goal", "faster checks", "--check", "sh check.sh",
            "--direction", "min", "--lock", "check.sh",
        )
        self.assertEqual(code, 0, output)
        self.assertIn("climb.py choose speed", output)
        log_path = self.repo / ".hill-climb/speed/log.jsonl"
        rows = [json.loads(line) for line in log_path.read_text().splitlines() if line]
        rows[0]["seconds"] = seconds
        log_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        return log_path

    def test_example_1_slow_independent_round_recommends_parallel(self):
        # Three independent 4-minute checks + 4-minute final check: 8 min together vs 16 min in sequence, same CPU.
        log_path = self.init_with_measured_seconds(240.0)
        code, output = self.run_climb(
            "choose", "--ideas", "3", "--independent", "yes", "--slots", "3",
            "--setup", "0", "--wait", "0", "--combine", "240", "--seq-extra", "240",
            "--assignment", "JOB-1",
        )
        self.assertEqual(code, 0, output)
        self.assertIn("Choice: parallel", output)
        self.assertIn("50.0% time", output)
        rows = [json.loads(line) for line in log_path.read_text().splitlines() if line]
        choice = rows[-1]
        self.assertEqual(choice["kind"], "choice")
        self.assertEqual(choice["recommendation"], "parallel")
        self.assertEqual(choice["seq_elapsed"], 960.0)
        self.assertEqual(choice["par_elapsed"], 480.0)
        self.assertEqual(choice["seq_cpu"], 960.0)
        self.assertEqual(choice["par_cpu"], 960.0)

        # Record observed overlapping worktree jobs separately from the choice.
        for label, start, end in (
            ("idea-a", "2026-12-29T10:00:00Z", "2026-12-29T10:04:00Z"),
            ("idea-b", "2026-12-29T10:00:10Z", "2026-12-29T10:04:10Z"),
            ("idea-c", "2026-12-29T10:00:20Z", "2026-12-29T10:04:20Z"),
        ):
            code, out = self.run_climb(
                "record-job", "--job", label, "--started", start, "--ended", end,
                "--guards-ok", "yes", "--kept", "yes", "--assignment", "JOB-1",
            )
            self.assertEqual(code, 0, out)

        assignments = self.tmp / "assignments.json"
        assignments.write_text(json.dumps([{"id": "JOB-1"}]))
        code, rep = self.run_climb("report", "--assignments", str(assignments), "--json")
        self.assertEqual(code, 0, rep)
        data = json.loads(rep)
        self.assertEqual(data["eligible"], 1)
        self.assertEqual(data["used_tool"], 1)
        self.assertEqual(data["choice_parallel"], 1)
        self.assertEqual(data["ran_together"], 1)

    def test_example_2_short_round_saves_three_percent_stays_sequential(self):
        log_path = self.init_with_measured_seconds(10.0)
        code, output = self.run_climb(
            "choose", "--ideas", "3", "--independent", "yes", "--slots", "3",
            "--setup", "9", "--wait", "5", "--combine", "5", "--assignment", "JOB-2",
        )
        self.assertEqual(code, 0, output)
        self.assertIn("Choice: sequential", output)
        self.assertIn("saves only 3.3% elapsed time", output)
        rows = [json.loads(line) for line in log_path.read_text().splitlines() if line]
        self.assertEqual(rows[-1]["recommendation"], "sequential")
        self.assertTrue(any("3.3%" in r for r in rows[-1]["reasons"]))

        # Ordinary try step runs one at a time; report counts it as one_at_a_time with a reason.
        Path("value.txt").write_text("8\n")
        code, out = self.run_climb("try", "small win")
        self.assertEqual(code, 0, out)
        # Tag the step's climb log with the assignment via assignments.json climb_log pointer.
        assignments = self.tmp / "assignments.json"
        assignments.write_text(json.dumps([{"id": "JOB-2", "climb_log": str(log_path)}]))
        code, rep = self.run_climb("report", "--assignments", str(assignments), "--logs", str(log_path), "--json")
        self.assertEqual(code, 0, rep)
        data = json.loads(rep)
        self.assertEqual(data["ran_one_at_a_time"], 1)
        self.assertEqual(data["ran_one_at_a_time_with_reason"], 1)

    def test_example_3_missed_start_still_counts_in_report(self):
        assignments = self.tmp / "assignments.json"
        jobs = self.tmp / "jobs.json"
        assignments.write_text(json.dumps([
            {"id": "JOB-MISSED-SEQ"},
            {"id": "JOB-MISSED-NO-RUN"},
        ]))
        jobs.write_text(json.dumps([
            {"assignment": "JOB-MISSED-SEQ", "started": "2026-12-29T10:00:00Z", "ended": "2026-12-29T10:05:00Z"},
            {"assignment": "JOB-MISSED-SEQ", "started": "2026-12-29T10:06:00Z", "ended": "2026-12-29T10:10:00Z"},
        ]))
        code, rep = self.run_climb(
            "report", "--assignments", str(assignments), "--jobs", str(jobs), "--json",
        )
        self.assertEqual(code, 0, rep)
        data = json.loads(rep)
        self.assertEqual(data["eligible"], 2)
        self.assertEqual(data["used_tool"], 0)
        self.assertEqual(data["missed_starts"], 2)
        self.assertEqual(data["ran_one_at_a_time"], 1)
        self.assertEqual(data["ran_one_at_a_time_with_reason"], 0)
        self.assertEqual(data["ran_unknown"], 1)
        self.assertEqual(data["ran_together"], 0)

    def test_missing_estimates_and_limits_record_reasons(self):
        log_path = self.init_with_measured_seconds(240.0)
        code, output = self.run_climb("choose", "--ideas", "3", "--independent", "yes", "--slots", "3")
        self.assertEqual(code, 0, output)
        self.assertIn("missing estimate: setup, wait, combine", output)

        # CPU increase over 25%: 3*240 + 240 = 960s vs 720s (+33.3% CPU).
        code, output = self.run_climb(
            "choose", "--ideas", "3", "--independent", "yes", "--slots", "3",
            "--setup", "0", "--wait", "0", "--combine", "240",
        )
        self.assertEqual(code, 0, output)
        self.assertIn("Choice: sequential", output)
        self.assertIn("adds 33.3% processor time", output)

        # Not independent and no room to run.
        code, output = self.run_climb(
            "choose", "--ideas", "3", "--independent", "no", "--slots", "1",
            "--setup", "0", "--wait", "0", "--combine", "0",
        )
        self.assertEqual(code, 0, output)
        self.assertIn("ideas are not independent", output)
        self.assertIn("no room to run separate jobs", output)
        rows = [json.loads(line) for line in log_path.read_text().splitlines() if line]
        self.assertEqual(sum(1 for r in rows if r["kind"] == "choice"), 3)

    def test_parallel_recommendation_never_infers_simultaneous_run(self):
        log_path = self.init_with_measured_seconds(240.0)
        code, _ = self.run_climb(
            "choose", "--ideas", "3", "--independent", "yes", "--slots", "3",
            "--setup", "0", "--wait", "0", "--combine", "240", "--seq-extra", "240",
            "--assignment", "JOB-NO-RECEIPT",
        )
        self.assertEqual(code, 0)
        assignments = self.tmp / "assignments.json"
        assignments.write_text(json.dumps([{"id": "JOB-NO-RECEIPT"}]))
        code, rep = self.run_climb("report", "--assignments", str(assignments), "--logs", str(log_path), "--json")
        self.assertEqual(code, 0, rep)
        data = json.loads(rep)
        self.assertEqual(data["choice_parallel"], 1)
        self.assertEqual(data["ran_together"], 0)
        self.assertEqual(data["ran_unknown"], 1)

    def test_skill_listing_and_build_brief_point_to_hill_climb(self):
        skill_text = (SKILL_DIR / "SKILL.md").read_text()
        self.assertIn("without waiting to be asked", skill_text.splitlines()[2])
        change_text = (ROOT / "dot_local/bin/executable_change").read_text()
        self.assertIn("open the hill-climb skill before editing", change_text)


if __name__ == "__main__":
    unittest.main()
