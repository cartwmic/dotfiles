"""collect.py starts no worker that has no file to scan.

`collect.py` scans the transcripts in a multiprocessing Pool. Each worker is a new interpreter that imports the module, and a pool sized by the CPUs
(39 on a 40-CPU machine) starts all of them even for a handful of files, which two chunks of work never reach. The pool is now as big as the chunks
of files to hand out, up to the same CPU count as before. These tests hold the size, and that main() uses it.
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
    def sizes(self, cpus, counts):
        with mock.patch.object(os, "cpu_count", return_value=cpus):
            return [collect.pool_size(n) for n in counts]

    def test_a_pool_has_a_worker_per_chunk_of_files_and_no_more(self):
        self.assertEqual(self.sizes(40, [0, 1, 4, 5, 8, 9, 12, 13]), [1, 1, 1, 2, 2, 3, 3, 4])

    def test_a_big_set_of_files_gets_the_workers_it_got_before(self):
        self.assertEqual(self.sizes(40, [1000]), [39])   # one fewer than the CPUs
        self.assertEqual(self.sizes(2, [1000]), [2])     # at least two
        self.assertEqual(self.sizes(1, [1000]), [2])
        self.assertEqual(self.sizes(None, [1000]), [3])  # CPU count unknown: 4 - 1

    def test_the_cpu_cap_still_holds_below_the_chunk_count(self):
        self.assertEqual(self.sizes(4, [40]), [3])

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
            self.assertEqual(SerialPool.sizes, [-(-files // 4)])   # 5 files: 2 workers, not 39
            self.assertEqual(SerialPool.chunksizes, [collect.CHUNK])
            self.assertTrue((out / "usage.sqlite").exists())


if __name__ == "__main__":
    unittest.main()
