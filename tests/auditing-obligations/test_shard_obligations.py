"""shard_obligations.py: disjoint slices by shared target, the same result every run, and a --verify that finds a split target, a row in two slices and a row in none.

Run: python3 tests/auditing-obligations/test_shard_obligations.py
"""
import support  # first: keeps the run out of the real log
import unittest
from pathlib import Path

import obligfix as fx


def register(rows):
    return fx.tsv(fx.folder() / "OBLIGATIONS.tsv", fx.COLUMNS, rows)


def shard_files(out):
    return sorted(p.name for p in Path(out).glob("shard-*.tsv"))


def ids_in(path):
    return [l.split("\t")[0] for l in Path(path).read_text().splitlines()[1:]]


class ShardTest(unittest.TestCase):
    def test_rows_with_one_target_share_a_slice_whatever_the_case_or_spacing_and_every_row_is_in_exactly_one_slice(self):
        reg, out = register(fx.REGISTER), fx.folder() / "shards"
        r = support.run("shard_obligations.py", reg, "--out", out, "--max-rows", "3")
        self.assertEqual(r.returncode, 0, r.stderr)
        slices = {n: ids_in(out / n) for n in shard_files(out)}
        self.assertEqual(sorted(i for ids in slices.values() for i in ids), ["O1", "O2", "O3", "O4", "O5"])  # each id once, none lost
        where = {i: n for n, ids in slices.items() for i in ids}
        self.assertEqual(where["O1"], where["O3"])  # "the nightly export job" and "The Nightly  Export Job"
        self.assertEqual(where["O2"], where["O5"])  # both about PR 1380
        self.assertTrue(all(len(ids) <= 3 for ids in slices.values()))
        self.assertEqual(support.run("shard_obligations.py", reg, "--verify", out).returncode, 0)

    def test_the_same_register_gives_byte_identical_slices_and_a_new_run_replaces_the_old_slices(self):
        reg = register(fx.REGISTER)
        a, b = fx.folder() / "a", fx.folder() / "b"
        for o in (a, b):
            self.assertEqual(support.run("shard_obligations.py", reg, "--out", o, "--max-rows", "2").returncode, 0)
        self.assertEqual({p.name: p.read_bytes() for p in a.iterdir()}, {p.name: p.read_bytes() for p in b.iterdir()})
        support.run("shard_obligations.py", reg, "--out", a, "--max-rows", "20")
        self.assertEqual(shard_files(a), ["shard-001.tsv"])

    def test_a_target_larger_than_the_limit_stays_whole_and_is_marked_oversize(self):
        reg = register([fx.ob(f"B{i}", "one big thing") for i in range(1, 5)] + [fx.ob("S1", "a small thing")])
        out = fx.folder() / "s"
        self.assertEqual(support.run("shard_obligations.py", reg, "--out", out, "--max-rows", "2").returncode, 0)
        index = [l.split("\t") for l in (out / "SHARDS.tsv").read_text().splitlines()]
        self.assertEqual(index[0], ["shard", "rows", "targets", "flag"])
        self.assertEqual([(r[1], r[3]) for r in index[1:]], [("4", "oversize"), ("1", "")])
        self.assertEqual(ids_in(out / "shard-001.tsv"), ["B1", "B2", "B3", "B4"])

    def test_verify_names_a_row_in_two_slices_a_row_in_none_and_a_target_split_across_slices(self):
        reg, out = register(fx.REGISTER), fx.folder() / "s"
        support.run("shard_obligations.py", reg, "--out", out, "--max-rows", "20")
        text = (out / "shard-001.tsv").read_text()
        header, rows = text.splitlines()[0], text.splitlines()[1:]
        (out / "shard-001.tsv").write_text("\n".join([header] + [r for r in rows if not r.startswith("O1\t")]) + "\n")        # O1 in no slice
        (out / "shard-002.tsv").write_text("\n".join([header, next(r for r in rows if r.startswith("O2\t"))]) + "\n")           # O2 in two slices, and its target split
        r = support.run("shard_obligations.py", reg, "--verify", out)
        self.assertEqual(r.returncode, 1)
        self.assertIn("O1: in the register and in no slice", r.stdout)
        self.assertIn("O2: in shard-001.tsv and shard-002.tsv", r.stdout)
        self.assertIn("is split across shard-001.tsv, shard-002.tsv", r.stdout)

    def test_a_register_that_breaks_the_schema_is_refused_and_so_is_bad_usage(self):
        bad = fx.folder() / "bad.tsv"
        bad.write_text("id\tsource\n")
        for args in (["--out", fx.folder() / "o"], ["--out", "x", "--verify", "y"], []):
            r = support.run("shard_obligations.py", bad, *args)
            self.assertEqual(r.returncode, 2, (args, r.stdout))
        self.assertEqual(support.run("shard_obligations.py", register(fx.REGISTER), "--out", fx.folder(), "--max-rows", "0").returncode, 2)


if __name__ == "__main__":
    unittest.main()
