"""scripts/test-select-report: the two switch-off numbers from workflows.jsonl (and the refusal rate from runs.jsonl). Read-only: the test checks the
input files are unchanged. Fixture rows only; the real logs are never read."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts/test-select-report"


def row(stage, run, **fields):
    return dict(workflow="change", stage=stage, run=run, **fields)


class TestSelectReport(unittest.TestCase):
    def report(self, workflows, runs=()):
        with tempfile.TemporaryDirectory() as tmp:
            wf, rn = Path(tmp) / "workflows.jsonl", Path(tmp) / "runs.jsonl"
            wf.write_text("".join(json.dumps(r) + "\n" for r in workflows))
            rn.write_text("".join(json.dumps(r) + "\n" for r in runs))
            before = (wf.read_bytes(), rn.read_bytes())
            got = subprocess.run([str(SCRIPT), "--workflows", str(wf), "--runs", str(rn)], capture_output=True, text=True)
            self.assertEqual(before, (wf.read_bytes(), rn.read_bytes()), "the report must not write")
        self.assertEqual(got.returncode, 0, got.stderr)
        return got.stdout

    def test_empty_logs_say_unknown(self):
        out = self.report([])
        self.assertIn("proven coupling misses: unknown", out)
        self.assertIn("median saving: unknown", out)

    def test_proven_misses_in_the_window_are_counted(self):
        rows = [row("test-select", f"r{i}", outcome="selective", seconds=50, full_baseline_seconds=300, select_seconds=1.0) for i in range(3)]
        rows += [row("select-miss", "r0", outcome="proven", proven=True), row("select-miss", "r1", outcome="proven", proven=True),
                 row("select-miss", "r2", outcome="dismissed", proven=False),
                 row("select-miss", "old", outcome="proven", proven=True)]   # not in the window: its run is not listed
        out = self.report(rows)
        self.assertIn("proven coupling misses, most in any 3 consecutive selective changes: 2 (switch off at 2)", out)

    def test_median_saving_uses_the_doc_formula_and_leaves_out_off_and_unknown(self):
        rows = [
            row("test-select", "a", outcome="selective", seconds=100, full_baseline_seconds=300, select_seconds=1.0),   # 200
            row("test-select", "b", outcome="selective", seconds=150, full_baseline_seconds=300, select_seconds=1.0),   # 150
            row("test-select", "c", outcome="full", seconds=290, full_baseline_seconds=300, select_seconds=2.0),        # min(0,10)-2 = -2
            row("test-select", "d", outcome="off", seconds=290, full_baseline_seconds=300, select_seconds=0.0),         # left out
            row("test-select", "e", outcome="selective", seconds=10, full_baseline_seconds="unknown", select_seconds=1.0),  # left out
        ]
        out = self.report(rows)
        self.assertIn("median saving over the last 5 test-select rows: 150.0 s from 3 rows", out)

    def test_two_misses_early_in_a_long_run_are_still_counted(self):
        # 25 selective changes; the two proven misses are in the first 20, not the newest 20. Some 20-window holds both.
        rows = [row("test-select", f"r{i}", outcome="selective", seconds=50, full_baseline_seconds=300, select_seconds=1.0) for i in range(25)]
        rows += [row("select-miss", "r0", outcome="proven", proven=True), row("select-miss", "r1", outcome="proven", proven=True)]
        self.assertIn("most in any 20 consecutive selective changes: 2 (switch off at 2)", self.report(rows))

    def test_misses_further_apart_than_twenty_are_not_added(self):
        rows = [row("test-select", f"r{i}", outcome="selective", seconds=50, full_baseline_seconds=300, select_seconds=1.0) for i in range(30)]
        rows += [row("select-miss", "r0", outcome="proven", proven=True), row("select-miss", "r29", outcome="proven", proven=True)]
        self.assertIn("most in any 20 consecutive selective changes: 1 (switch off at 2)", self.report(rows))

    def test_a_saving_just_under_sixty_is_not_rounded_up_to_sixty(self):
        rows = [row("test-select", f"r{i}", outcome="selective", seconds=100.4, full_baseline_seconds=160.0, select_seconds=1.0) for i in range(20)]
        self.assertIn("median saving over the last 20 test-select rows: 59.6 s", self.report(rows))

    def test_two_proven_misses_on_one_run_count_as_two(self):
        rows = [row("test-select", f"r{i}", outcome="selective", seconds=50, full_baseline_seconds=300, select_seconds=1.0) for i in range(20)]
        rows += [row("select-miss", "r3", outcome="proven", proven=True, failing_suite="tests/a"), row("select-miss", "r3", outcome="proven", proven=True, failing_suite="tests/b")]
        self.assertIn("most in any 20 consecutive selective changes: 2 (switch off at 2)", self.report(rows))

    def test_a_reused_run_name_counts_a_miss_once_against_the_selection_it_names(self):
        # two selections share a run name; the one proven miss names the first one's head, so it is one miss, not two
        rows = [row("test-select", "abc", outcome="selective", seconds=50, full_baseline_seconds=300, select_seconds=1.0, selected_head="h1", head="h1"),
                row("test-select", "abc", outcome="selective", seconds=50, full_baseline_seconds=300, select_seconds=1.0, selected_head="h2", head="h2")]
        rows += [row("test-select", f"r{i}", outcome="selective", seconds=50, full_baseline_seconds=300, select_seconds=1.0) for i in range(18)]
        rows += [row("select-miss", "abc", outcome="proven", proven=True, selective_head="h1")]
        self.assertIn("most in any 20 consecutive selective changes: 1 (switch off at 2)", self.report(rows))

    def test_a_saving_of_exactly_sixty_is_not_below_sixty_even_when_floats_disagree(self):
        # 512.3 - 452.3 is 59.99999999999994 in binary floating point; as decimals it is exactly 60
        rows = [row("test-select", f"r{i}", outcome="selective", seconds=452.3, full_baseline_seconds=512.3, select_seconds=1.0) for i in range(20)]
        out = self.report(rows)
        self.assertIn("not below 60 s", out)
        self.assertNotIn("switch off:", out)

    def test_a_median_just_under_sixty_says_it_is_below_sixty(self):
        # ten savings of 59.9 and ten of 60.0: the median is 59.95, which prints as 60.0 but is below 60
        rows = [row("test-select", f"a{i}", outcome="selective", seconds=100.1, full_baseline_seconds=160.0, select_seconds=1.0) for i in range(10)]
        rows += [row("test-select", f"b{i}", outcome="selective", seconds=100.0, full_baseline_seconds=160.0, select_seconds=1.0) for i in range(10)]
        out = self.report(rows)
        self.assertIn("below 60 s: switch off", out)

    def test_a_median_of_exactly_sixty_is_not_below(self):
        rows = [row("test-select", f"r{i}", outcome="selective", seconds=100.0, full_baseline_seconds=160.0, select_seconds=1.0) for i in range(20)]
        self.assertIn("not below 60 s", self.report(rows))

    def test_refusal_rate_comes_from_plain_runs(self):
        runs = [{"mode": "plain", "outcome": "refused"}, {"mode": "plain", "outcome": "selected"}, {"mode": "plain", "outcome": "selected"}, {"mode": "plain", "outcome": "selected"}]
        self.assertIn("plain-mode refusal rate: 25.0% (1 of 4 list calls", self.report([], runs))


if __name__ == "__main__":
    unittest.main()
