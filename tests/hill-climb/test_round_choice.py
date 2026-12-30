import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
import threading


ROOT = Path(__file__).resolve().parents[2]
SKILL_DIR = ROOT / "dot_local/share/agent-harness/canonical/skills/hill-climb"
CLIMB_SCRIPT = SKILL_DIR / "scripts/executable_climb.py"
CHANGE_SCRIPT = ROOT / "dot_local/bin/executable_change"
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("climb_round_choice", CLIMB_SCRIPT)
climb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(climb)


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def run_climb_cli(cwd, env, *args):
    return subprocess.run(
        [sys.executable, str(CLIMB_SCRIPT), *args],
        cwd=cwd, env=env, capture_output=True, text=True,
    )


class PureRoundChoiceTest(unittest.TestCase):
    def test_step_repetition_factor_and_step_duration(self):
        self.assertEqual(climb.step_repetition_factor(1, False), 1)
        self.assertEqual(climb.step_repetition_factor(3, False), 4)
        self.assertEqual(climb.step_repetition_factor(3, True), 8)
        self.assertEqual(climb.step_repetition_factor(4, True), 8)

        check_s, step_s = climb.step_duration(
            {"runs": 3, "paired": False},
            [
                {"kind": "baseline", "seconds": 10.0},
                {"kind": "choice", "seconds": 999.0},
                {"kind": "step", "seconds": 20.0},
            ],
        )
        self.assertEqual(check_s, 15.0)
        self.assertEqual(step_s, 60.0)

    def test_evaluate_round_choice_thresholds_and_explicit_cpu(self):
        ok = climb.evaluate_round_choice(
            240.0, 240.0, ideas=3, independent="yes", slots=3,
            setup=0.0, wait=0.0, combine=240.0, seq_extra=240.0,
            seq_cpu=960.0, par_cpu=960.0,
        )
        self.assertEqual(ok["recommendation"], "parallel")
        self.assertEqual(ok["time_saving_pct"], 50.0)
        self.assertEqual(ok["cpu_increase_pct"], 0.0)

        boundary = climb.evaluate_round_choice(
            120.0, 120.0, ideas=3, independent="yes", slots=3,
            setup=0.0, wait=0.0, combine=120.0, seq_extra=0.0,
            seq_cpu=400.0, par_cpu=500.0,
        )
        self.assertEqual(boundary["recommendation"], "parallel")

        short = climb.evaluate_round_choice(
            10.0, 10.0, ideas=3, independent="yes", slots=3,
            setup=9.0, wait=5.0, combine=5.0, seq_extra=0.0,
            seq_cpu=30.0, par_cpu=35.0,
        )
        self.assertEqual(short["recommendation"], "sequential")
        self.assertTrue(any("3.3%" in r for r in short["reasons"]))

        over_cpu = climb.evaluate_round_choice(
            240.0, 240.0, ideas=3, independent="yes", slots=3,
            setup=0.0, wait=0.0, combine=240.0, seq_extra=0.0,
            seq_cpu=720.0, par_cpu=960.0,
        )
        self.assertEqual(over_cpu["recommendation"], "sequential")
        self.assertTrue(any("33.3% processor time" in r for r in over_cpu["reasons"]))

        missing_cpu = climb.evaluate_round_choice(
            240.0, 240.0, ideas=3, independent="yes", slots=3,
            setup=0.0, wait=0.0, combine=240.0, seq_extra=240.0,
        )
        self.assertEqual(missing_cpu["recommendation"], "sequential")
        self.assertEqual(missing_cpu["missing"], ["seq_cpu", "par_cpu"])

        blocked = climb.evaluate_round_choice(
            240.0, 240.0, ideas=3, independent="no", slots=1,
            setup=0.0, wait=0.0, combine=0.0, seq_cpu=720.0, par_cpu=720.0,
        )
        self.assertEqual(blocked["recommendation"], "sequential")
        self.assertTrue(any("not independent" in r for r in blocked["reasons"]))
        self.assertTrue(any("no room" in r for r in blocked["reasons"]))

        with self.assertRaises(climb.Fail):
            climb.evaluate_round_choice(10.0, 10.0, setup=-1.0)

    def test_intervals_overlap_and_dedupe(self):
        t0 = datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc)
        t1 = datetime(2026, 12, 29, 10, 4, tzinfo=timezone.utc)
        t2 = datetime(2026, 12, 29, 10, 8, tzinfo=timezone.utc)
        t3 = datetime(2026, 12, 29, 10, 2, tzinfo=timezone.utc)
        self.assertFalse(climb.intervals_overlap([(t0, t1), (t1, t2)]))
        self.assertTrue(climb.intervals_overlap([(t0, t1), (t3, t2)]))

        dup = climb.dedupe_jobs([
            {"assignment": "A1", "job": "idea-1", "worktree": "/tmp/wt1", "started": "2026-12-29T10:00:00Z", "ended": "2026-12-29T10:04:00Z"},
            {"assignment": "A1", "job": "idea-1", "started": "2026-12-29T02:00:00-08:00", "ended": "2026-12-29T02:04:00-08:00"},
            {"assignment": "A1", "started": "2026-12-29T10:00:00Z", "ended": "2026-12-29T10:04:00Z"},
        ])
        self.assertEqual(len(dup), 1)

        two_named_plus_anon = climb.dedupe_jobs([
            {"assignment": "A2", "started": "2026-12-29T10:00:00Z", "ended": "2026-12-29T10:04:00Z"},
            {"assignment": "A2", "job": "idea-1", "started": "2026-12-29T10:00:00Z", "ended": "2026-12-29T10:04:00Z"},
            {"assignment": "A2", "job": "idea-2", "started": "2026-12-29T10:00:00Z", "ended": "2026-12-29T10:04:00Z"},
        ])
        self.assertEqual(len(two_named_plus_anon), 2)

    def test_classify_assignment_partial_and_timestamp_order(self):
        partial_par = climb.classify_assignment(
            "A-PARTIAL",
            [{"kind": "choice", "recommendation": "parallel", "inputs": {"ideas": 3}, "reasons": [], "ts": "2026-12-29T10:00:00Z"}],
            [{"assignment": "A-PARTIAL", "job": "idea-1", "started": "2026-12-29T10:01:00Z", "ended": "2026-12-29T10:05:00Z"}],
        )
        self.assertEqual(partial_par["ran"], "unknown")

        only_combined_step = climb.classify_assignment(
            "A-COMBINE",
            [
                {"kind": "choice", "recommendation": "parallel", "inputs": {"ideas": 3}, "reasons": [], "ts": "2026-12-29T10:00:00Z"},
                {"kind": "step", "step": 1, "ts": "2026-12-29T10:08:00Z"},
            ],
            [],
        )
        self.assertEqual(only_combined_step["ran"], "unknown")

        late_seq_choice = climb.classify_assignment(
            "A-LATE",
            [
                {"kind": "step", "step": 1, "ts": "2026-12-29T10:02:00Z"},
                {"kind": "choice", "recommendation": "sequential", "reasons": ["too short"], "ts": "2026-12-29T10:10:00Z"},
            ],
            [],
        )
        self.assertEqual(late_seq_choice["ran"], "one_at_a_time")
        self.assertFalse(late_seq_choice["one_at_a_time_with_reason"])

        future_par_choice = climb.classify_assignment(
            "A-FUTURE-PAR",
            [
                {"kind": "choice", "recommendation": "sequential", "reasons": ["short round"], "ts": "2026-12-29T10:00:00Z"},
                {"kind": "step", "step": 1, "ts": "2026-12-29T10:02:00Z"},
                {"kind": "choice", "recommendation": "parallel", "inputs": {"ideas": 3}, "reasons": [], "ts": "2026-12-29T10:10:00Z"},
            ],
            [],
        )
        self.assertEqual(future_par_choice["ran"], "one_at_a_time")
        self.assertTrue(future_par_choice["one_at_a_time_with_reason"])

        same_sec_par = climb.classify_assignment(
            "A-SAME-SEC",
            [
                {"kind": "choice", "recommendation": "sequential", "reasons": ["short round"], "ts": "2026-12-29T10:00:00Z"},
                {"kind": "step", "step": 1, "ts": "2026-12-29T10:02:00Z"},
                {"kind": "choice", "recommendation": "parallel", "inputs": {"ideas": 3}, "reasons": [], "ts": "2026-12-29T10:02:00Z"},
            ],
            [],
        )
        self.assertEqual(same_sec_par["ran"], "one_at_a_time")
        self.assertTrue(same_sec_par["one_at_a_time_with_reason"])

        pooled_partial = climb.classify_assignment(
            "A-POOLED",
            [
                {"kind": "choice", "recommendation": "parallel", "inputs": {"ideas": 3}, "reasons": [], "ts": "2026-12-29T10:00:00Z"},
                {"kind": "choice", "recommendation": "parallel", "inputs": {"ideas": 3}, "reasons": [], "ts": "2026-12-29T10:10:00Z"},
                {"kind": "choice", "recommendation": "parallel", "inputs": {"ideas": 3}, "reasons": [], "ts": "2026-12-29T10:20:00Z"},
            ],
            [
                {"assignment": "A-POOLED", "job": "r1", "started": "2026-12-29T10:01:00Z", "ended": "2026-12-29T10:05:00Z"},
                {"assignment": "A-POOLED", "job": "r2", "started": "2026-12-29T10:11:00Z", "ended": "2026-12-29T10:15:00Z"},
                {"assignment": "A-POOLED", "job": "r3", "started": "2026-12-29T10:21:00Z", "ended": "2026-12-29T10:25:00Z"},
            ],
        )
        self.assertEqual(pooled_partial["ran"], "unknown")

        tool_on_dup = climb.classify_assignment(
            "A-TOOL-DUP",
            [],
            [
                {"assignment": "A-TOOL-DUP", "job": "idea-1", "started": "2026-12-29T10:00:00Z", "ended": "2026-12-29T10:04:00Z"},
                {"assignment": "A-TOOL-DUP", "started": "2026-12-29T10:00:00Z", "ended": "2026-12-29T10:04:00Z", "tool": "hill-climb"},
            ],
        )
        self.assertTrue(tool_on_dup["used_tool"])
        self.assertEqual(tool_on_dup["ran"], "one_at_a_time")

        job_then_seq_step = climb.classify_assignment(
            "A-MIXED",
            [
                {"kind": "choice", "recommendation": "sequential", "reasons": ["short round"], "ts": "2026-12-29T10:10:00Z"},
                {"kind": "step", "step": 1, "ts": "2026-12-29T10:12:00Z"},
            ],
            [{"assignment": "A-MIXED", "job": "old", "started": "2026-12-29T10:00:00Z", "ended": "2026-12-29T10:04:00Z"}],
        )
        self.assertEqual(job_then_seq_step["ran"], "one_at_a_time")
        self.assertTrue(job_then_seq_step["one_at_a_time_with_reason"])

    def test_line_3_complete_state_table(self):
        cases = [
            ("never-opened-no-jobs", [], [], False, None, "unknown", False, []),
            (
                "never-opened-seq-jobs",
                [],
                [
                    {"assignment": "never-opened-seq-jobs", "started": "2026-12-29T10:00:00Z", "ended": "2026-12-29T10:04:00Z"},
                    {"assignment": "never-opened-seq-jobs", "started": "2026-12-29T10:05:00Z", "ended": "2026-12-29T10:09:00Z"},
                ],
                False, None, "one_at_a_time", False, [],
            ),
            (
                "never-opened-overlapping-jobs",
                [],
                [
                    {"assignment": "never-opened-overlapping-jobs", "job": "a", "started": "2026-12-29T10:00:00Z", "ended": "2026-12-29T10:04:00Z"},
                    {"assignment": "never-opened-overlapping-jobs", "job": "b", "started": "2026-12-29T10:01:00Z", "ended": "2026-12-29T10:05:00Z"},
                ],
                False, None, "together", False, [],
            ),
            (
                "refused-init",
                [{"kind": "refused", "why": "A guard already fails", "assignment": "refused-init", "ts": "2026-12-29T10:00:00Z"}],
                [],
                True, None, "unknown", False, [],
            ),
            (
                "init-and-try-no-choose",
                [
                    {"kind": "baseline", "score": 10, "ts": "2026-12-29T10:00:00Z"},
                    {"kind": "step", "step": 1, "ts": "2026-12-29T10:02:00Z"},
                ],
                [],
                True, None, "one_at_a_time", False, [],
            ),
            (
                "choose-seq-and-try",
                [
                    {"kind": "choice", "recommendation": "sequential", "reasons": ["saves only 3.3% elapsed time (needs at least 33.3%)"], "ts": "2026-12-29T10:00:00Z"},
                    {"kind": "step", "step": 1, "ts": "2026-12-29T10:02:00Z"},
                ],
                [],
                True, "sequential", "one_at_a_time", True, ["saves only 3.3% elapsed time (needs at least 33.3%)"],
            ),
            (
                "choose-par-no-jobs",
                [{"kind": "choice", "recommendation": "parallel", "inputs": {"ideas": 3}, "reasons": [], "ts": "2026-12-29T10:00:00Z"}],
                [],
                True, "parallel", "unknown", False, [],
            ),
            (
                "choose-par-partial-jobs",
                [{"kind": "choice", "recommendation": "parallel", "inputs": {"ideas": 3}, "reasons": [], "ts": "2026-12-29T10:00:00Z"}],
                [{"assignment": "choose-par-partial-jobs", "job": "j1", "started": "2026-12-29T10:01:00Z", "ended": "2026-12-29T10:04:00Z"}],
                True, "parallel", "unknown", False, [],
            ),
            (
                "choose-par-serialized-jobs-then-combined-try",
                [
                    {"kind": "choice", "recommendation": "parallel", "inputs": {"ideas": 3}, "reasons": [], "ts": "2026-12-29T10:00:00Z"},
                    {"kind": "step", "step": 1, "ts": "2026-12-29T10:20:00Z"},
                ],
                [
                    {"assignment": "choose-par-serialized-jobs-then-combined-try", "job": "j1", "started": "2026-12-29T10:01:00Z", "ended": "2026-12-29T10:05:00Z"},
                    {"assignment": "choose-par-serialized-jobs-then-combined-try", "job": "j2", "started": "2026-12-29T10:06:00Z", "ended": "2026-12-29T10:10:00Z"},
                    {"assignment": "choose-par-serialized-jobs-then-combined-try", "job": "j3", "started": "2026-12-29T10:11:00Z", "ended": "2026-12-29T10:15:00Z"},
                ],
                True, "parallel", "one_at_a_time", False, [],
            ),
            (
                "choose-par-overlapping-jobs-then-combined-try",
                [
                    {"kind": "choice", "recommendation": "parallel", "inputs": {"ideas": 3}, "reasons": [], "ts": "2026-12-29T10:00:00Z"},
                    {"kind": "step", "step": 1, "ts": "2026-12-29T10:08:00Z"},
                ],
                [
                    {"assignment": "choose-par-overlapping-jobs-then-combined-try", "job": "j1", "started": "2026-12-29T10:01:00Z", "ended": "2026-12-29T10:05:00Z"},
                    {"assignment": "choose-par-overlapping-jobs-then-combined-try", "job": "j2", "started": "2026-12-29T10:02:00Z", "ended": "2026-12-29T10:06:00Z"},
                    {"assignment": "choose-par-overlapping-jobs-then-combined-try", "job": "j3", "started": "2026-12-29T10:03:00Z", "ended": "2026-12-29T10:07:00Z"},
                ],
                True, "parallel", "together", False, [],
            ),
        ]
        for aid, climb_rows, job_rows, used, choice, ran, with_reason, reasons in cases:
            with self.subTest(case=aid):
                got = climb.classify_assignment(aid, climb_rows, job_rows)
                self.assertEqual(got["used_tool"], used)
                self.assertEqual(got["choice"], choice)
                self.assertEqual(got["ran"], ran)
                self.assertEqual(got["one_at_a_time_with_reason"], with_reason)
                self.assertEqual(got["choice_reasons"], reasons)

    def test_guide_examples_parse_against_cli(self):
        import shlex
        skill_text = (SKILL_DIR / "SKILL.md").read_text()
        blocks = []
        in_block = False
        buf = []
        for line in skill_text.splitlines():
            if line.strip() == "```":
                if in_block:
                    blocks.append("\n".join(buf))
                    buf = []
                in_block = not in_block
            elif in_block:
                buf.append(line)
        parsed_init = 0
        for block in blocks:
            joined = block.replace("\\\n", " ")
            if 'python3 "$CLIMB" init ' in joined:
                argv = shlex.split(joined.replace("<id>", "JOB-EX"))[2:]
                args = climb.parse(argv)
                self.assertEqual(args.command, "init")
                self.assertEqual(args.assignment, "JOB-EX")
                parsed_init += 1
        self.assertEqual(parsed_init, 2)
        for sample in (
            ["try", "my idea", "--name", "speed-b"],
            ["choose", "--name", "speed-b", "--ideas", "3", "--independent", "yes", "--slots", "3",
             "--setup", "0", "--wait", "0", "--combine", "240", "--seq-cpu", "960", "--par-cpu", "960"],
            ["record-job", "--name", "speed-b", "--job", "j1", "--started", "2026-12-29T10:00:00Z", "--ended", "2026-12-29T10:04:00Z"],
        ):
            climb.parse(sample)


class RoundChoiceJourneyTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.env = {**os.environ, "HILL_CLIMB_HOME": str(self.tmp)}
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "test@example.com")
        git(self.repo, "config", "user.name", "Test")
        (self.repo / "part_a.txt").write_text("10\n")
        (self.repo / "part_b.txt").write_text("10\n")
        (self.repo / "part_c.txt").write_text("10\n")
        (self.repo / "check.sh").write_text(
            'python3 -c "print(sum(int(open(f).read()) for f in (\'part_a.txt\', \'part_b.txt\', \'part_c.txt\')))"\n'
        )
        (self.repo / "guard.sh").write_text(
            'python3 -c "assert all(int(open(f).read()) > 0 for f in (\'part_a.txt\', \'part_b.txt\', \'part_c.txt\'))"\n'
        )
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "start")

    def set_baseline_seconds(self, seconds):
        log_path = self.repo / ".hill-climb/speed/log.jsonl"
        rows = [json.loads(line) for line in log_path.read_text().splitlines() if line]
        rows[0]["seconds"] = seconds
        log_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        return log_path

    def test_example_1_full_three_worktree_journey_and_combined_try(self):
        res = run_climb_cli(
            self.repo, self.env,
            "init", "speed", "--goal", "lower sum", "--check", "sh check.sh",
            "--guard", "sh guard.sh", "--direction", "min",
            "--lock", "check.sh", "--lock", "guard.sh", "--assignment", "JOB-1",
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("--seq-cpu S --par-cpu S", res.stdout)
        self.set_baseline_seconds(240.0)

        res = run_climb_cli(
            self.repo, self.env,
            "choose", "--ideas", "3", "--independent", "yes", "--slots", "3",
            "--setup", "0", "--wait", "0", "--combine", "240",
            "--seq-extra", "240", "--seq-cpu", "960", "--par-cpu", "960",
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("Choice: parallel (saves 50.0% time, +0.0% CPU)", res.stdout)

        best = git(self.repo, "rev-parse", "HEAD")
        worktrees = []
        specs = [
            (1, "part_a.txt", "6\n"),
            (2, "part_b.txt", "7\n"),
            (3, "part_c.txt", "8\n"),
        ]
        for idx, _, _ in specs:
            wt = self.tmp / f"wt-{idx}"
            git(self.repo, "worktree", "add", "--detach", str(wt), best)
            worktrees.append(wt)

        start_barrier = threading.Barrier(3)

        def run_worktree_job(spec_item):
            idx, fname, new_val = spec_item
            wt = worktrees[idx - 1]
            (wt / fname).write_text(new_val)
            git(wt, "add", fname)
            git(wt, "commit", "-q", "-m", f"idea {idx}")
            started_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            start_barrier.wait(timeout=10)
            score_val = float(subprocess.run(["sh", "check.sh"], cwd=wt, check=True, capture_output=True, text=True).stdout.strip())
            subprocess.run(["sh", "guard.sh"], cwd=wt, check=True, capture_output=True)
            ended_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            patch = self.tmp / f"idea-{idx}.patch"
            patch.write_bytes(subprocess.run(
                ["git", "diff", "--binary", "--default-prefix", best, "HEAD"],
                cwd=wt, check=True, capture_output=True,
            ).stdout)
            return idx, wt, score_val, started_iso, ended_iso, patch

        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(run_worktree_job, specs))

        patches = []
        for idx, wt, score_val, started_iso, ended_iso, patch in results:
            self.assertLess(score_val, 30.0)
            patches.append(patch)
            rec = run_climb_cli(
                self.repo, self.env,
                "record-job", "--job", f"idea-{idx}", "--started", started_iso, "--ended", ended_iso,
                "--worktree", str(wt), "--score", str(score_val), "--guards-ok", "yes",
            )
            self.assertEqual(rec.returncode, 0, rec.stdout + rec.stderr)

        for wt in worktrees:
            git(self.repo, "worktree", "remove", "--force", str(wt))

        patch_args = [str(p) for p in patches]
        git(self.repo, "apply", "--check", "--index", *patch_args)
        git(self.repo, "apply", "--index", *patch_args)
        combined = run_climb_cli(self.repo, self.env, "try", "combine three winning ideas")
        self.assertEqual(combined.returncode, 0, combined.stdout + combined.stderr)
        self.assertIn("kept", combined.stdout)
        self.assertIn("21 (was 30", combined.stdout)

        assignments = self.tmp / "assignments.json"
        assignments.write_text(json.dumps([{"id": "JOB-1"}]))
        rep = run_climb_cli(self.repo, self.env, "report", "--assignments", str(assignments), "--json")
        self.assertEqual(rep.returncode, 0, rep.stdout + rep.stderr)
        data = json.loads(rep.stdout)
        self.assertEqual(data["eligible"], 1)
        self.assertEqual(data["used_tool"], 1)
        self.assertEqual(data["choice_parallel"], 1)
        self.assertEqual(data["ran_together"], 1)

    def test_example_2_short_round_sequential_without_climb_log_link(self):
        res = run_climb_cli(
            self.repo, self.env,
            "init", "speed", "--goal", "lower sum", "--check", "sh check.sh",
            "--direction", "min", "--lock", "check.sh", "--assignment", "JOB-2",
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.set_baseline_seconds(10.0)

        res = run_climb_cli(
            self.repo, self.env,
            "choose", "--ideas", "3", "--independent", "yes", "--slots", "3",
            "--setup", "9", "--wait", "5", "--combine", "5", "--seq-cpu", "30", "--par-cpu", "35",
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("Choice: sequential", res.stdout)
        self.assertIn("3.3%", res.stdout)

        (self.repo / "part_a.txt").write_text("8\n")
        res = run_climb_cli(self.repo, self.env, "try", "small win")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

        assignments = self.tmp / "assignments.json"
        assignments.write_text(json.dumps([{"id": "JOB-2"}]))
        rep = run_climb_cli(self.repo, self.env, "report", "--assignments", str(assignments), "--json")
        self.assertEqual(rep.returncode, 0, rep.stdout + rep.stderr)
        data = json.loads(rep.stdout)
        self.assertEqual(data["used_tool"], 1)
        self.assertEqual(data["ran_one_at_a_time"], 1)
        self.assertEqual(data["ran_one_at_a_time_with_reason"], 1)

        git(self.repo, "switch", "-q", "main")
        res = run_climb_cli(
            self.repo, self.env,
            "init", "speed-b", "--goal", "second climb", "--check", "sh check.sh",
            "--direction", "min", "--lock", "check.sh", "--assignment", "JOB-2B",
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        res = run_climb_cli(
            self.repo, self.env,
            "choose", "--name", "speed-b", "--ideas", "3", "--independent", "yes", "--slots", "3",
            "--setup", "9", "--wait", "5", "--combine", "5", "--seq-cpu", "30", "--par-cpu", "35",
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        (self.repo / "part_b.txt").write_text("8\n")
        res = run_climb_cli(self.repo, self.env, "try", "second climb win", "--name", "speed-b")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

        refused = run_climb_cli(
            self.repo, self.env,
            "init", "speed-refused", "--goal", "bad guard", "--check", "sh check.sh",
            "--guard", "false", "--direction", "min", "--assignment", "JOB-REFUSED",
        )
        self.assertEqual(refused.returncode, 1)

        dup_name = run_climb_cli(
            self.repo, self.env,
            "init", "speed", "--goal", "name owned by JOB-2", "--check", "sh check.sh",
            "--direction", "min", "--assignment", "JOB-DUP-NAME",
        )
        self.assertEqual(dup_name.returncode, 1)

        git(self.repo, "switch", "-q", "main")
        reused_after_refusal = run_climb_cli(
            self.repo, self.env,
            "init", "speed-refused", "--goal", "later succeeds", "--check", "sh check.sh",
            "--direction", "min", "--lock", "check.sh", "--assignment", "JOB-REUSED-NAME",
        )
        self.assertEqual(reused_after_refusal.returncode, 0, reused_after_refusal.stdout + reused_after_refusal.stderr)

        assignments.write_text(json.dumps([
            {"id": "JOB-2"},
            {"id": "JOB-2B"},
            {"id": "JOB-REFUSED"},
            {"id": "JOB-DUP-NAME"},
            {"id": "JOB-REUSED-NAME"},
        ]))
        rep = run_climb_cli(self.repo, self.env, "report", "--assignments", str(assignments), "--json")
        self.assertEqual(rep.returncode, 0, rep.stdout + rep.stderr)
        by_id = {item["id"]: item for item in json.loads(rep.stdout)["items"]}
        self.assertEqual(by_id["JOB-2B"]["ran"], "one_at_a_time")
        self.assertTrue(by_id["JOB-2B"]["one_at_a_time_with_reason"])
        self.assertTrue(by_id["JOB-REFUSED"]["used_tool"])
        self.assertEqual(by_id["JOB-REFUSED"]["ran"], "unknown")
        self.assertTrue(by_id["JOB-DUP-NAME"]["used_tool"])
        self.assertEqual(by_id["JOB-DUP-NAME"]["ran"], "unknown")
        self.assertTrue(by_id["JOB-REUSED-NAME"]["used_tool"])
        self.assertEqual(by_id["JOB-REUSED-NAME"]["ran"], "unknown")

        fresh = self.tmp / "fresh-repo"
        fresh.mkdir()
        git(fresh, "init", "-q", "-b", "main")
        git(fresh, "config", "user.email", "test@example.com")
        git(fresh, "config", "user.name", "Test")
        (fresh / "x.txt").write_text("1\n")
        git(fresh, "add", ".")
        git(fresh, "commit", "-q", "-m", "init")
        bad_first = run_climb_cli(
            fresh, self.env,
            "init", "BAD_UPPER", "--goal", "g", "--check", "echo 1",
            "--direction", "min", "--assignment", "JOB-FRESH-REFUSED",
        )
        self.assertEqual(bad_first.returncode, 1)
        fresh_assign = self.tmp / "fresh-assign.json"
        fresh_assign.write_text(json.dumps([{"id": "JOB-FRESH-REFUSED"}]))
        fresh_rep = run_climb_cli(fresh, self.env, "report", "--assignments", str(fresh_assign), "--json")
        self.assertEqual(fresh_rep.returncode, 0, fresh_rep.stdout + fresh_rep.stderr)
        fresh_item = json.loads(fresh_rep.stdout)["items"][0]
        self.assertTrue(fresh_item["used_tool"])
        self.assertEqual(fresh_item["ran"], "unknown")

        reuse = run_climb_cli(fresh, self.env, "reuse", "speed")
        self.assertEqual(reuse.returncode, 0, reuse.stdout + reuse.stderr)
        self.assertIn("--assignment", reuse.stdout)

    def test_example_3_missed_starts_dedupe_multirepo_and_action_log(self):
        extra_repo = self.tmp / "extra"
        extra_repo.mkdir()
        git(extra_repo, "init", "-q", "-b", "main")
        git(extra_repo, "config", "user.email", "test@example.com")
        git(extra_repo, "config", "user.name", "Test")
        (extra_repo / "other.txt").write_text("1\n")
        git(extra_repo, "add", ".")
        git(extra_repo, "commit", "-q", "-m", "extra")

        res = run_climb_cli(
            self.repo, self.env,
            "init", "speed", "--goal", "lower sum", "--check", "sh check.sh",
            "--direction", "min", "--repo", str(extra_repo), "--lock", "check.sh",
            "--assignment", "JOB-MULTI",
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        rec = run_climb_cli(
            extra_repo, self.env,
            "record-job", "--job", "single", "--started", "2026-12-29T10:00:00Z", "--ended", "2026-12-29T10:04:00Z",
        )
        self.assertEqual(rec.returncode, 0, rec.stdout + rec.stderr)

        bad = run_climb_cli(
            extra_repo, self.env,
            "record-job", "--job", "bad", "--started", "2026-12-29T10:05:00Z", "--ended", "2026-12-29T10:01:00Z",
        )
        self.assertEqual(bad.returncode, 1)

        missing_flag = run_climb_cli(
            extra_repo, self.env,
            "record-job", "--job", "missing-end", "--started", "2026-12-29T10:05:00Z",
        )
        self.assertNotEqual(missing_flag.returncode, 0)

        no_edit_try = run_climb_cli(extra_repo, self.env, "try", "nothing changed")
        self.assertEqual(no_edit_try.returncode, 1)

        assignments = self.tmp / "assignments.json"
        jobs = self.tmp / "jobs.json"
        assignments.write_text(json.dumps([
            {"id": "JOB-MULTI"},
            {"id": "JOB-MISSED-SEQ"},
            {"id": "JOB-MISSED-NONE"},
        ]))
        jobs.write_text(json.dumps([
            {"assignment": "JOB-MULTI", "started": "2026-12-29T10:00:00Z", "ended": "2026-12-29T10:04:00Z"},
            {"assignment": "JOB-MISSED-SEQ", "started": "2026-12-29T11:00:00Z", "ended": "2026-12-29T11:05:00Z"},
            {"assignment": "JOB-MISSED-SEQ", "started": "2026-12-29T11:06:00Z", "ended": "2026-12-29T11:10:00Z"},
        ]))
        rep = run_climb_cli(
            extra_repo, self.env,
            "report", "--assignments", str(assignments), "--jobs", str(jobs), "--json",
        )
        self.assertEqual(rep.returncode, 0, rep.stdout + rep.stderr)
        data = json.loads(rep.stdout)
        self.assertEqual(data["eligible"], 3)
        self.assertEqual(data["used_tool"], 1)
        self.assertEqual(data["missed_starts"], 2)
        self.assertEqual(data["ran_together"], 0)
        self.assertEqual(data["ran_one_at_a_time"], 2)
        self.assertEqual(data["ran_unknown"], 1)

        actions_path = self.repo / ".hill-climb/actions.jsonl"
        actions = [json.loads(line) for line in actions_path.read_text().splitlines() if line]
        self.assertTrue(any(a["command"] == "record-job" and a["outcome"] == "ok" and a["action_id"] for a in actions))
        self.assertTrue(any(a["command"] == "record-job" and a["outcome"] == "error" for a in actions))
        self.assertTrue(any(a["command"] == "record-job" and a["outcome"] == "error" and "required: --ended" in a.get("error", "") for a in actions))
        self.assertTrue(any(a["command"] == "try" and a["outcome"] == "error" and "No change to try" in a.get("error", "") for a in actions))
        rep_action = next(a for a in actions if a["command"] == "report" and a["outcome"] == "ok")
        self.assertEqual(rep_action["eligible"], 3)
        self.assertEqual(len(rep_action["items"]), 3)

    def test_real_change_brief_and_skill_frontmatter(self):
        text = (SKILL_DIR / "SKILL.md").read_text()
        frontmatter = text.split("---", 2)[1]
        desc_line = next(line for line in frontmatter.splitlines() if line.startswith("description:"))
        self.assertIn("across one or many repos", desc_line)
        self.assertIn("without waiting to be asked", desc_line)

        prefix = self.tmp / ".local"
        (prefix / "bin").mkdir(parents=True)
        (prefix / "share").mkdir(parents=True)
        os.symlink(CHANGE_SCRIPT, prefix / "bin/change")
        os.symlink(ROOT / "dot_local/share/agent-harness", prefix / "share/agent-harness")
        intent_path = self.tmp / "intent.json"
        record = {
            "repo": "cartwmic/sample-personal",
            "source": "owner request",
            "lines": ["1. Speed up the check."],
            "exclusions": [],
            "plane": "Plane: AGENT-688",
            "design": "design: skipped small reversible change",
            "exceptions": [],
            "examples": ["Check runs faster."],
        }
        canonical = json.dumps({
            "repo": record["repo"], "source": record["source"], "lines": record["lines"],
            "exclusions": record["exclusions"], "plane": record["plane"], "design": record["design"],
            "exceptions": record["exceptions"], "examples": record["examples"],
        }, separators=(",", ":"))
        record["sha256"] = hashlib.sha256(canonical.encode()).hexdigest()
        intent_path.write_text(json.dumps(record))

        brief_env = {**os.environ, "HOME": str(self.tmp), "XDG_STATE_HOME": str(self.tmp / "state")}
        res = subprocess.run(
            ["node", str(prefix / "bin/change"), "brief", str(intent_path)],
            cwd=self.repo, env=brief_env, capture_output=True, text=True,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("open the hill-climb skill before editing", res.stdout)


if __name__ == "__main__":
    unittest.main()
