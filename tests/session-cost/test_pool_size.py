"""collect.py starts no worker that has no file to scan.

`collect.py` scans the transcripts in a multiprocessing Pool. Each worker is a new interpreter that imports the module, and a pool sized by the CPUs
(39 on a 40-CPU machine) starts all of them even for a handful of files, which two chunks of work never reach. The pool is now as big as the chunks
of files to hand out, up to the worker count (4 unless --workers says otherwise). These tests hold the size, and that main() uses it.
Run: python3 -m unittest discover -s tests/session-cost
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SHARE = ROOT / "dot_local/share/token-efficiency"
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(SHARE))
import collect  # noqa: E402
import test_session_cost as sc  # noqa: E402  (its hand-written logs; only the fixture is used, no test class)


class SerialPool:
    """What main() sees of a Pool, run in this process; the sizes asked for are kept."""
    sizes = []
    chunksizes = []

    def __init__(self, n):
        SerialPool.sizes.append(n)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def imap_unordered(self, fn, items, chunksize=1):
        SerialPool.chunksizes.append(chunksize)
        return map(fn, items)


class PoolSize(unittest.TestCase):
    def sizes(self, counts, workers=None):
        return [collect.pool_size(n, workers) for n in counts]

    def test_a_pool_has_a_worker_per_chunk_of_files_and_no_more(self):
        self.assertEqual(self.sizes([0, 1, 4, 5, 8, 9, 12, 13]), [1, 1, 1, 2, 2, 3, 3, 4])

    def test_a_big_set_of_files_gets_the_default_four_whatever_the_cpu_count(self):
        for cpus in (1, 2, 40, 48, None):
            with mock.patch.object(os, "cpu_count", return_value=cpus):
                self.assertEqual(self.sizes([1000]), [4])

    def test_the_requested_count_caps_the_pool(self):
        self.assertEqual(self.sizes([1000], 8), [8])
        self.assertEqual(self.sizes([1000], 1), [1])
        self.assertEqual(self.sizes([40], 16), [10])

    def test_main_scans_with_a_pool_of_that_size_and_hands_files_out_in_that_chunk(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            sc.write_logs(home)
            out = Path(tmp) / "out"
            SerialPool.sizes, SerialPool.chunksizes = [], []
            with mock.patch.object(collect, "ROOT", str(home / ".claude/projects")), mock.patch.object(collect, "Pool", SerialPool), \
                    mock.patch.object(os, "cpu_count", return_value=40):
                collect.main(str(out))
            files = len(sc.FILES)
            self.assertEqual(SerialPool.sizes, [collect.pool_size(files)])
            self.assertEqual(SerialPool.sizes, [-(-files // 4)])   # 5 files: 2 workers, not 4
            self.assertEqual(SerialPool.chunksizes, [collect.CHUNK])
            self.assertTrue((out / "usage.sqlite").exists())


if __name__ == "__main__":
    unittest.main()
