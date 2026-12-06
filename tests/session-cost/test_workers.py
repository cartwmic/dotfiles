"""How many scanner processes collect.py, rereads.py and session_cost.py --refresh start.
Each script runs for real, as a command, on a pretend 48-CPU host with the process pool replaced by a recorder
that scans one file at a time and writes the size it was asked for. Empty transcript files bring the count of files up to
what a pool of 16 can use: collect.py never starts a worker that has no chunk of files to scan.
Run: python3 -m unittest discover -s tests/session-cost
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_session_cost import FILES, SHARE, write_logs  # noqa: E402

RUNNER = '''
import multiprocessing, os, runpy, sys
os.cpu_count = lambda: 48

class RecordingPool:
    def __init__(self, processes=None):
        with open(os.environ["POOL_LOG"], "a") as fh:
            fh.write("%s\\n" % processes)
    def __enter__(self):
        return self
    def __exit__(self, *exc):
        return False
    def imap_unordered(self, fn, items, chunksize=1):
        return map(fn, items)

multiprocessing.Pool = RecordingPool
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
'''
REREADS_WINDOW = ["--since", "2026-11-15T00:00:00Z", "--until", "2026-11-16T00:00:00Z"]
NOW = ["--now", "2026-11-20T00:00:00Z"]
FILLER = 70


class WorkerCountTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.home = cls.tmp / "home"
        write_logs(cls.home)
        for n in range(FILLER):
            (cls.home / ".claude/projects/-proj" / ("filler-%d.jsonl" % n)).write_text("")
        cls.runner = cls.tmp / "runner.py"
        cls.runner.write_text(RUNNER)
        cls.pool_log = cls.tmp / "pool.log"
        first = cls.start("collect.py", str(cls.home / ".local/state/token-efficiency"))
        assert first.returncode == 0, first.stderr

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def start(cls, script, *args):
        cls.pool_log.write_text("")
        env = dict(os.environ, HOME=str(cls.home), POOL_LOG=str(cls.pool_log), PYTHONDONTWRITEBYTECODE="1")
        return subprocess.run([sys.executable, str(cls.runner), str(SHARE / script), *args],
                              capture_output=True, text=True, env=env, timeout=120, cwd=cls.tmp)

    def pool_sizes(self):
        return [int(n) for n in self.pool_log.read_text().split()]

    def assertPoolSizes(self, result, expected):
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.pool_sizes(), expected)

    def assertRefused(self, result, text):
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("--workers: " + text, result.stderr)
        self.assertEqual(self.pool_sizes(), [])

    def out_dir(self, name):
        return str(self.tmp / name)

    def commands(self, name):
        out = self.out_dir(name)
        return {
            "collect.py": ("collect.py", out),
            "rereads.py": ("rereads.py", *REREADS_WINDOW),
            "session_cost.py": ("session_cost.py", "--refresh", "--db", out + "/usage.sqlite"),
        }

    def test_collect_with_no_flag_uses_four_workers_on_a_48_cpu_host(self):
        self.assertPoolSizes(self.start("collect.py", self.out_dir("a")), [4])

    def test_collect_takes_more_workers_on_request(self):
        for n in (8, 16):
            with self.subTest(workers=n):
                self.assertPoolSizes(self.start("collect.py", self.out_dir("b"), "--workers", str(n)), [n])

    def test_collect_takes_fewer_workers_on_request(self):
        self.assertPoolSizes(self.start("collect.py", "--workers", "1", self.out_dir("c")), [1])

    def test_rereads_with_no_flag_uses_four_workers(self):
        self.assertPoolSizes(self.start("rereads.py", *REREADS_WINDOW), [4])

    def test_rereads_takes_the_flag(self):
        self.assertPoolSizes(self.start("rereads.py", *REREADS_WINDOW, "--workers", "8"), [8])

    def test_refresh_with_no_flag_uses_four_workers(self):
        r = self.start("session_cost.py", "--refresh", "--db", self.out_dir("d") + "/usage.sqlite", *NOW)
        self.assertPoolSizes(r, [4])

    def test_refresh_takes_the_flag(self):
        r = self.start("session_cost.py", "--refresh", "--workers", "16", "--db", self.out_dir("e") + "/usage.sqlite", *NOW)
        self.assertPoolSizes(r, [16])

    def test_the_flag_without_refresh_starts_no_pool(self):
        self.assertPoolSizes(self.start("session_cost.py", "--workers", "8", *NOW), [])

    def workstreams(self, name, *flags):
        out = self.out_dir(name)
        r = self.start("session_cost.py", "workstreams", "--since", "2026-11-15", "--db", out + "/usage.sqlite",
                       "--t3-db", out + "/none", "--ledger", out + "/none", *flags)
        self.assertNotEqual(r.returncode, 0)   # no T3 database or ledger here: the run stops after collecting
        return self.pool_sizes()

    def test_workstreams_collection_uses_four_workers(self):
        self.assertEqual(self.workstreams("f"), [4])

    def test_workstreams_collection_takes_the_flag(self):
        self.assertEqual(self.workstreams("f2", "--workers", "8"), [8])

    def test_a_count_below_one_is_refused_the_same_way_by_all_three(self):
        for script, args in self.commands("g").items():
            for bad in ("0", "-3"):
                with self.subTest(script=script, workers=bad):
                    self.assertRefused(self.start(*args, "--workers", bad), "must be 1 or more, got " + bad)

    def test_a_count_that_is_not_a_number_is_refused(self):
        for script, args in self.commands("h").items():
            with self.subTest(script=script):
                self.assertRefused(self.start(*args, "--workers", "many"), "must be a whole number of 1 or more, got 'many'")

    def test_a_refused_count_writes_no_database(self):
        self.start("collect.py", self.out_dir("i"), "--workers", "0")
        self.assertFalse(Path(self.out_dir("i")).exists())

    def test_each_run_logs_the_workers_it_used_and_how_it_ended(self):
        out = Path(self.out_dir("j"))
        self.assertPoolSizes(self.start("collect.py", str(out), "--workers", "8"), [8])
        rec = json.loads((out / "log.jsonl").read_text().splitlines()[-1])
        self.assertEqual((rec["action"], rec["workers"], rec["outcome"], rec["files"]), ("collect", 8, "ok", len(FILES) + FILLER))
        self.assertIn("seconds", rec)
        self.assertEqual(len(rec["run"]), 12)

    def test_a_failed_run_is_logged_with_its_workers(self):
        out = Path(self.out_dir("k"))
        (out / "usage.sqlite.new").mkdir(parents=True)
        r = self.start("collect.py", str(out), "--workers", "2")
        self.assertNotEqual(r.returncode, 0)
        rec = json.loads((out / "log.jsonl").read_text().splitlines()[-1])
        self.assertEqual((rec["action"], rec["workers"], rec["outcome"]), ("collect", 2, "failed"))
        self.assertIn("error", rec)


if __name__ == "__main__":
    unittest.main()
