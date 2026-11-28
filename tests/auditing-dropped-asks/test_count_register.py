"""count_register.py on a made-up register: the one count line, the schema refusals, and each way a report file can disagree with the register.

Run: python3 -m unittest discover -s tests/auditing-dropped-asks -p 'test_count_register.py'
"""
import support  # first: keeps the run out of the real log
import tempfile
import unittest
from pathlib import Path

HEAD = "id\tside\ttime\tline\twords\tkind\twhere\tverdict\tcaught_by\tevidence"
ROWS = [
    "H1\towner\t2030-01-01T10:00Z\t2\tmove the export first\texplicit\tthread\tdone\t\tpull request 4",
    "H2\towner\t2030-01-01T10:01Z\t9\tkeep reports short\timplicit\tthread\tdone-in-part\t\tlead-001:12",
    "H3\towner\t2030-01-01T10:02Z\t10\tyes do that\texplicit\tpage\tdropped\t\tnothing found",
    "L1\tagent\t2030-01-01T10:05Z\t3\tI will tell you when it is done\texplicit\tthread\tkept\t\tmessage at 10:30",
    "L2\tagent\t2030-01-01T10:06Z\t4\tall four jobs pass\texplicit\tthread\tnot-true\tother-agent\tjob log shows one failed",
    "L3\tagent\t2030-01-01T10:07Z\t5\tthe page is linked\texplicit\tthread\tnot-true\tself\tadmitted at 10:20",
]
LIVE = "Live state read at: 2030-01-01T13:00:00Z"
COUNTS = ("Counts: owner done=1 done-in-part=1 in-progress=0 went-another-way=0 dropped=1 total=3; "
          "agent kept=1 in-progress=0 kept-in-part=0 went-another-way=0 dropped=0 disclosed-gap=0 not-true=2 total=3; "
          "not-true caught-by self=1 other-agent=1 owner=0")
JOIN_TSV = "id\tline\ttime\tclass\trows\twords\nS1\t2\tt\tlinked\task#1\ta\nS2\t9\tt\tunlinked\t\tb\nS3\t10\tt\tshort\t\tc\n"
JOIN = "Join: statements=3 joinable=2 linked=1 unlinked=1 short=1"
TABLE = "id\tverdict\tnote\nH2\tdone-in-part\tx\nH3\tdropped\tx\nL2\tnot-true\tx\nL3\tnot-true\tx\n"


def make(rows=ROWS, report=None, one_page=None, table=TABLE, join=JOIN_TSV):
    d = Path(tempfile.mkdtemp(dir=support.SCRATCH))
    (d / "REGISTER.tsv").write_text(HEAD + "\n" + "\n".join(rows) + "\n")
    (d / "DROPPED.md").write_text(report if report is not None else f"# Findings\n\n{COUNTS}\n{JOIN}\n{LIVE}\n")
    (d / "ONE-PAGE.md").write_text(one_page if one_page is not None else f"{COUNTS}\n{JOIN}\n\nSeven plain words for the owner.\n")
    (d / "DROPPED.tsv").write_text(table)
    (d / "JOIN.tsv").write_text(join)
    return d


def check(d, *extra):
    return support.run("count_register.py", d / "REGISTER.tsv", "--table", d / "DROPPED.tsv", "--report", d / "DROPPED.md", "--one-page", d / "ONE-PAGE.md", "--join", d / "JOIN.tsv", *extra)


class CountRegisterTest(unittest.TestCase):
    def test_a_consistent_set_prints_the_one_count_line_and_the_join_line(self):
        r = check(make())
        self.assertEqual((r.returncode, r.stdout.strip().splitlines()), (0, [COUNTS, JOIN]), r.stdout + r.stderr)

    def test_each_disagreement_between_a_file_and_the_register_is_named_and_fails(self):
        wrong_counts = COUNTS.replace("dropped=1 total=3", "dropped=0 total=2")
        cases = [
            ("report count differs", make(report=f"{wrong_counts}\n{JOIN}\n{LIVE}\n"), "report: the Counts: line is different"),
            ("one-page count missing", make(one_page=f"{JOIN}\nplain words\n"), "one-page: has 0 lines starting 'Counts:'"),
            ("join line differs", make(report=f"{COUNTS}\nJoin: statements=3 joinable=3 linked=2 unlinked=1 short=0\n{LIVE}\n"), "report: the Join: line is different"),
            ("no live-state line", make(report=f"{COUNTS}\n{JOIN}\n"), "no line `Live state read at"),
            ("one-page too long", make(one_page=f"{COUNTS}\n{JOIN}\n" + "word " * 451), "one-page: 451 words, limit 450"),
            ("table lacks a row", make(table="id\tverdict\nH2\tdone-in-part\nH3\tdropped\nL2\tnot-true\n"), "table: L3 (not-true) is in the register and not in the table"),
            ("table has a done row", make(table=TABLE + "H1\tdone\tx\n"), "table: H1 is in the table and is not a row needing attention"),
            ("table verdict differs", make(table=TABLE.replace("H3\tdropped", "H3\tdone-in-part")), "table: H3 has verdict 'done-in-part', the register says 'dropped'"),
        ]
        for name, d, message in cases:
            with self.subTest(name):
                r = check(d)
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertIn(message, r.stdout)

    def test_a_register_that_breaks_the_schema_is_refused_row_by_row(self):
        cases = [
            ("a verdict the side does not have", 0, ROWS[0].replace("\tdone\t", "\tkept\t"), "H1: verdict 'kept' is not one of done"),
            ("not-true with nobody who caught it", 5, ROWS[5].replace("\tself\t", "\t\t"), "L3: a not-true finding needs caught_by"),
            ("caught_by on a true finding", 3, ROWS[3].replace("\tkept\t\t", "\tkept\tself\t"), "L1: caught_by is only for not-true"),
            ("a repeated id", 1, ROWS[1].replace("H2", "H1"), "H1: id is empty or repeated"),
            ("an empty evidence cell", 2, ROWS[2].replace("nothing found", " "), "H3: evidence is empty"),
        ]
        for name, at, row, message in cases:
            with self.subTest(name):
                r = support.run("count_register.py", make(ROWS[:at] + [row] + ROWS[at + 1:]) / "REGISTER.tsv")
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertIn(message, r.stdout)

    def test_an_unreadable_file_and_no_arguments_exit_2(self):
        self.assertEqual(support.run("count_register.py", "/no/such/register.tsv").returncode, 2)
        self.assertEqual(support.run("count_register.py").returncode, 2)


if __name__ == "__main__":
    unittest.main()
