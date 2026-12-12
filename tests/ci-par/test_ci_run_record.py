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
mise-tests\tpool\t2026-12-08T14:11:40.2Z     95 s  cpu    22  exit 0  python3 scripts/unittest-ids.py discover -s tests/agent-browser -p test_login_fill.py -v
tests\tLinux checks\t2026-12-08T14:06:48.6Z unit-cpu (cpu s, wall s, cpu/wall, unit): by CPU, from each unit's own wait4
tests\tLinux checks\t2026-12-08T14:06:48.6Z     152.0   130.0  1.17  tests/t3-workflows
tests\tLinux checks\t2026-12-08T14:06:48.6Z      30.5   109.0  0.28  tests/agent-browser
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

    def test_each_unit_keeps_its_cpu_wall_and_ratio_and_the_longest_is_named(self):
        rec = load().log_record(LOG)
        self.assertEqual(rec["units"][0], {"platform": "linux", "name": "tests/t3-workflows", "cpu": 152.0, "wall": 130.0, "ratio": 1.17})
        self.assertEqual([u["platform"] for u in rec["units"]], ["linux", "linux", "macos"])
        self.assertEqual(rec["units"][2]["cpu"], 22.0)
        self.assertEqual(rec["longest_unit"]["name"], "tests/t3-workflows")

    def test_a_missing_line_is_null_not_zero(self):
        rec = load().log_record("nothing here\n")
        self.assertTrue(all(v is None for v in rec.values()), rec)

    def test_jobs_get_queue_run_and_step_seconds(self):
        api = {"jobs": [{"name": "tests", "conclusion": "success", "created_at": "2026-12-08T13:59:20Z", "started_at": "2026-12-08T13:59:24Z",
                         "completed_at": "2026-12-08T14:06:51Z",
                         "steps": [{"name": "s", "started_at": "2026-12-08T13:59:25Z", "completed_at": "2026-12-08T13:59:30Z"}]}]}
        jobs = load().jobs_record(api)
        self.assertEqual(jobs["tests"], {"conclusion": "success", "queued": 4, "secs": 447, "no_runner": False, "steps": {"s": 5}})
        json.dumps(jobs)

    def test_a_skipped_job_with_out_of_order_times_has_no_duration(self):
        api = {"jobs": [{"name": "guard", "conclusion": "skipped", "created_at": "2026-12-08T14:21:03Z", "started_at": "2026-12-08T14:21:03Z",
                         "completed_at": "2026-12-08T14:20:55Z", "steps": []}]}
        self.assertIsNone(load().jobs_record(api)["guard"]["secs"])

    def test_a_cancelled_job_with_no_step_and_no_runner_is_marked_as_a_stall(self):
        api = {"jobs": [{"name": "mise-tests", "conclusion": "cancelled", "runner_name": "", "created_at": "2026-12-08T16:11:52Z",
                         "started_at": "2026-12-08T16:11:52Z", "completed_at": "2026-12-08T16:26:55Z", "steps": []}]}
        self.assertTrue(load().jobs_record(api)["mise-tests"]["no_runner"])

    def test_a_job_whose_log_cannot_be_read_is_left_out_not_fatal(self):
        mod = load()
        def fake_gh(*args):
            if args[-1].endswith("/2/logs"):
                raise mod.subprocess.CalledProcessError(1, "gh")
            return "log of " + args[-1].split("/")[-2]
        mod.gh = fake_gh
        api = {"jobs": [{"id": 1, "steps": [{}]}, {"id": 2, "steps": [{}]}, {"id": 3, "steps": []}]}
        self.assertEqual(mod.run_log("9", "o/r", api), "log of 1")


    def test_the_lever_and_its_effect_are_recorded_and_null_when_not_given(self):
        mod = load()
        mod.gh = lambda *a: "{}" if a[0] == "api" else ""
        mod.LOG = "/dev/null"
        import contextlib, io
        for argv, want in ((["9"], (None, None)), (["9", "--lever", "abc fix", "--effect", "cpu -20%"], ("abc fix", "cpu -20%"))):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                mod.main(argv)
            rec = json.loads(out.getvalue())
            self.assertEqual((rec["lever"], rec["effect"]), want)


if __name__ == "__main__":
    unittest.main()
