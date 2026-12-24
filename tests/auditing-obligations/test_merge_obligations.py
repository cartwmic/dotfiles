"""merge_obligations.py: worker files become one register with a number on every row, repeats dropped, and a row that breaks the schema stops the merge.

Run: python3 tests/auditing-obligations/test_merge_obligations.py
"""
import support  # first: keeps the run out of the real log
import unittest

import obligfix as fx


def worker(rows):
    return fx.tsv(fx.folder() / "w.tsv", fx.COLUMNS, rows)


class MergeTest(unittest.TestCase):
    def test_empty_ids_are_numbered_in_order_across_files_and_a_workers_own_unique_id_is_kept(self):
        a = worker([fx.ob("", "t1"), fx.ob("KEEP-1", "t2")])
        b = worker([fx.ob("", "t3", words="Another ask")])
        out = fx.folder() / "OBLIGATIONS.tsv"
        r = support.run("merge_obligations.py", a, b, "--out", out)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([l.split("\t")[0] for l in out.read_text().splitlines()[1:]], ["O1", "KEEP-1", "O2"])

    def test_a_numbered_id_never_collides_with_one_a_worker_chose(self):
        a = worker([fx.ob("O1", "t1"), fx.ob("", "t2"), fx.ob("O1", "t3", words="Same id, other words")])
        out = fx.folder() / "o.tsv"
        self.assertEqual(support.run("merge_obligations.py", a, "--out", out).returncode, 0)
        ids = [l.split("\t")[0] for l in out.read_text().splitlines()[1:]]
        self.assertEqual((ids[0], len(set(ids))), ("O1", 3))

    def test_the_same_message_quoted_twice_is_one_row_and_the_same_words_at_another_time_are_two(self):
        a = worker([fx.ob("", "t1"), fx.ob("", "t1"), fx.ob("", "t1", words="Different words")])
        out = fx.folder() / "o.tsv"
        later = fx.ob("", "t1")
        later[fx.COLUMNS.index("time")] = "2031-01-01T00:00:00Z"   # refs are counted anew in each run, so only the time tells the two messages apart
        b = worker([later])
        r = support.run("merge_obligations.py", a, b, "--out", out)
        self.assertIn("(1 repeated rows dropped)", r.stdout)
        self.assertEqual(len(out.read_text().splitlines()), 4)
        self.assertEqual(support.log_lines()[-1]["dropped_duplicates"], 1)

    def test_a_row_that_breaks_the_schema_stops_the_merge_and_writes_nothing(self):
        a = worker([fx.ob("", "t1"), fx.ob("", "", type_="ask"), fx.ob("", "t3", kind="maybe")])
        out = fx.folder() / "o.tsv"
        r = support.run("merge_obligations.py", a, "--out", out)
        self.assertEqual(r.returncode, 1)
        self.assertIn("target is empty", r.stdout)
        self.assertIn("kind 'maybe' is not explicit or implicit", r.stdout)
        self.assertFalse(out.exists())

    def test_a_wrong_header_no_rows_and_a_missing_file_exit_2_or_1(self):
        bad = fx.folder() / "bad.tsv"
        bad.write_text("id\twords\n1\tx\n")
        self.assertEqual(support.run("merge_obligations.py", bad, "--out", fx.folder() / "o").returncode, 1)
        empty = worker([])
        self.assertEqual(support.run("merge_obligations.py", empty, "--out", fx.folder() / "o").returncode, 2)
        self.assertEqual(support.run("merge_obligations.py", "/no/such", "--out", fx.folder() / "o").returncode, 2)


if __name__ == "__main__":
    unittest.main()
