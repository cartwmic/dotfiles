"""scripts/ci-run-record.py: one run's log and jobs API answer become one JSON record; a number the log lacks is null, never zero."""
import importlib.util
import json
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "ci-run-record.py"
LOG = """\
tests\tLinux checks\t2026-12-08T14:06:48.7Z   tests/kgate: 3 ran, 1 skipped
tests\tLinux checks\t2026-12-08T14:06:48.7Z   tests/hub: 4 ran, 0 skipped
tests\tLinux checks\t2026-12-08T14:06:48.7Z ci-par: 138 suites (4 at a time), 384 per-test ids (16 at a time), wall 417.1s, serial sum 3040s, 0 failed
tests\tLinux checks\t2026-12-08T14:06:48.7Z unit-cpu total: 1260 cpu-s over 148 units; machine busy 1458 cpu-s; coverage 86%; utilisation 87% of 4 cpus x 417s
tests\tLog\t2026-12-08T14:06:48.8Z full-suite wall time: 428 s
full-suite-time\tLog\t2026-12-08T14:12:00.0Z last suite job ended: 421 s after the run started
mise-tests\tcores\t2026-12-08T14:09:36.8Z macos hw.ncpu=3 mem=7516192768
mise-tests\tpool\t2026-12-08T14:11:40.1Z --- 42 commands, 10 at a time, 120 s wall, 238 cpu-s
"""


def load():
    spec = importlib.util.spec_from_file_location("ci_run_record", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class RunRecordTest(unittest.TestCase):
    def test_the_log_lines_become_fields(self):
        rec = load().log_record(LOG)
        self.assertEqual((rec["full_suite_wall"], rec["ci_par_wall"], rec["sigma_unit_cpu"], rec["busy_cpu"]), (428, 417.1, 1260.0, 1458.0))
        self.assertEqual((rec["coverage_pct"], rec["utilisation_pct"], rec["macos_ncpu"], rec["macos_pool_wall"], rec["macos_pool_cpu"]), (86.0, 87.0, 3, 120.0, 238.0))
        self.assertEqual((rec["ran"], rec["skipped"]), (7, 1))
        self.assertEqual(rec["last_job_end"], 421)

    def test_a_missing_line_is_null_not_zero(self):
        rec = load().log_record("nothing here\n")
        self.assertTrue(all(v is None for v in rec.values()), rec)

    def test_jobs_get_queue_run_and_step_seconds(self):
        api = {"jobs": [{"name": "tests", "conclusion": "success", "created_at": "2026-12-08T13:59:20Z", "started_at": "2026-12-08T13:59:24Z",
                         "completed_at": "2026-12-08T14:06:51Z",
                         "steps": [{"name": "s", "started_at": "2026-12-08T13:59:25Z", "completed_at": "2026-12-08T13:59:30Z"}]}]}
        jobs = load().jobs_record(api)
        self.assertEqual(jobs["tests"], {"conclusion": "success", "queued": 4, "secs": 447, "steps": {"s": 5}})
        json.dumps(jobs)

    def test_a_skipped_job_with_out_of_order_times_has_no_duration(self):
        api = {"jobs": [{"name": "guard", "conclusion": "skipped", "created_at": "2026-12-08T14:21:03Z", "started_at": "2026-12-08T14:21:03Z",
                         "completed_at": "2026-12-08T14:20:55Z", "steps": []}]}
        self.assertIsNone(load().jobs_record(api)["guard"]["secs"])


if __name__ == "__main__":
    unittest.main()
