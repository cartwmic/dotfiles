"""The bytes a job writes to disk (docs/kgate.md, "Record" and "Report").
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_kgate as TK  # noqa: E402  (renders kgate once, and gives the fake ssh and op)

K = TK.K
GIB = 2**30


class DiskBytes(unittest.TestCase):
    STAT = "8:64 rbytes=1 wbytes=700 rios=1 wios=2 dbytes=0 dios=0\n252:1 rbytes=1 wbytes=700 rios=1 wios=2\n8:80 \n8:0 rbytes=0 wbytes=11\n"

    def test_written_bytes_are_summed_over_the_real_disks_once(self):
        # 252:1 is the encryption layer on 8:64: the kernel counts the same bytes for both
        self.assertEqual(K.disk_write_bytes(self.STAT, real=lambda dev: dev != "252:1"), 711)
        self.assertEqual(K.disk_write_bytes("", real=lambda dev: True), 0, "an empty file is a job that wrote nothing")

    def test_no_file_is_null_and_not_zero(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(K.read_disk_writes(d))
            Path(d, "io.stat").write_text("9999:1 rbytes=0 wbytes=5\n")
            self.assertEqual(K.read_disk_writes(d), 5, "a device this kernel does not list still counts")


class Jobs(unittest.TestCase):
    for _name in ("kgate", "launcher", "records", "calls", "op_env", "profile"):
        locals()[_name] = getattr(TK.Black, _name)

    def setUp(self):
        TK.Black.setUp(self)
        self.cgroup = self.tmp / "cgroup"
        self.cgroup.mkdir()
        self.env = {"KGATE_CGROUP": str(self.cgroup)}

    def run_job(self, *args, **env):
        done = self.kgate(*args, env={**self.env, **env})
        return done, self.records()[-1]

    def test_the_bytes_written_to_disk_are_recorded_with_no_key_set_and_null_without_the_file(self):
        _, rec = self.run_job("--", "true")
        self.assertIsNone(rec["disk_write_bytes"])
        self.assertEqual(rec["exit"], 0, "a missing file never fails a job")
        (self.cgroup / "io.stat").write_text("9999:1 rbytes=4 wbytes=123456 rios=1 wios=1\n")
        _, rec = self.run_job("--", "true")
        self.assertEqual(rec["disk_write_bytes"], 123456)


class Report(unittest.TestCase):
    BASE = {"cmd": "t", "repo": "r", "node": "n", "exit": 0, "pod_start_s": 1.0, "duration_s": 5.0, "peak_bytes": 2 * GIB, "mem_limit": "1Gi"}

    def test_a_row_has_the_median_of_the_bytes_written_to_disk(self):
        row = K.report_row(("r", "t", "other"), [dict(self.BASE, disk_write_bytes=n) for n in (10, 30, 500)] + [self.BASE])
        self.assertEqual(row["disk_write_median_bytes"], 30, "a record without the number is left out")
        self.assertIsNone(K.report_row(("r", "t", "other"), [self.BASE])["disk_write_median_bytes"])


if __name__ == "__main__":
    unittest.main()
