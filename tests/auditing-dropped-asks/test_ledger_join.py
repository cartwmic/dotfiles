"""ledger_join.py against a made-up ledger: the dump, and the join's three classes with the six-word rule.

Run: python3 -m unittest discover -s tests/auditing-dropped-asks -p 'test_ledger_join.py'
"""
import support  # first: keeps the run out of the real log
import json
import tempfile
import unittest
from pathlib import Path

ROWS = {
    "asks": [{"id": 7, "summary": "Export order", "question": "Should the nightly export run before the report job starts?", "answer": "yes", "options": ["Before", "After"]}],
    "decisions": [{"id": 3, "summary": "Muted colours", "why": "He said the dashboard colours should stay muted, in his words."}],
    "owed": [{"id": 5, "what": "Tell him the export order changed", "why": "promised"}],
    "grants": [],
}
FAKE_LEDGER = 'case "$2" in\n' + "".join(f"  {k}) echo '{json.dumps(v)}' ;;\n" for k, v in ROWS.items()) + "  *) exit 1 ;;\nesac\n"


def statements(*items):
    path = Path(tempfile.mkdtemp(dir=support.SCRATCH)) / "statements.jsonl"
    path.write_text("".join(json.dumps({"id": i, "time": "2030-01-01T10:00:00Z", "line": n, "text": t}) + "\n" for n, (i, t) in enumerate(items, 1)))
    return path


class LedgerJoinTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bin = support.fake_executable(Path(support.SCRATCH) / "fake-ledger", FAKE_LEDGER)

    def dump(self):
        d = Path(tempfile.mkdtemp(dir=support.SCRATCH))
        r = support.run("ledger_join.py", "dump", d, "--ledger", self.bin)
        self.assertEqual(r.returncode, 0, r.stderr)
        return d

    def test_dump_saves_every_kind_and_the_time_it_was_read_and_refuses_when_there_is_no_ledger(self):
        d = self.dump()
        self.assertEqual({k: len(json.loads((d / f"{k}.json").read_text())) for k in ROWS}, {k: len(v) for k, v in ROWS.items()})
        self.assertRegex((d / "READ-AT.txt").read_text(), r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\n$")
        r = support.run("ledger_join.py", "dump", d, "--ledger", "no-such-ledger-command")
        self.assertEqual(r.returncode, 2)
        self.assertIn("no ledger command", r.stderr)

    def test_a_statement_is_linked_by_six_quoted_words_in_any_text_field_and_short_or_unlinked_otherwise(self):
        ledger_dir, out = self.dump(), Path(tempfile.mkdtemp(dir=support.SCRATCH))
        s = statements(
            ("S1", "SHOULD the nightly export run BEFORE the report job starts, please"),
            ("S2", "keep the dashboard colours muted, he said it, and the dashboard colours should stay muted"),
            ("S3", "Tell him the export order changed"),
            ("S4", "Tell him the export order"),
            ("S5", "Please rename the weekly archive folder to something shorter before Friday"),
            ("S6", "yes do that"),
        )
        r = support.run("ledger_join.py", "join", "--statements", s, "--ledger-dir", ledger_dir, "--out", out)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "Join: statements=6 joinable=4 linked=3 unlinked=1 short=2 agent=0 cannot_tell=0 cannot_tell_unlinked=0")
        rows = {c[0]: c[3:5] + c[5:6] for c in (l.split("\t") for l in (out / "JOIN.tsv").read_text().splitlines()[1:])}
        self.assertEqual(rows, {"S1": ["linked", "ask#7", "91"], "S2": ["linked", "decision#3", "40"], "S3": ["linked", "owed#5", "100"], "S4": ["short", "", "0"], "S5": ["unlinked", "", "0"], "S6": ["short", "", "0"]})
        self.assertEqual(json.loads((out / "JOIN-META.json").read_text())["ledger_read_at"], (ledger_dir / "READ-AT.txt").read_text().strip())

    def test_join_refuses_a_ledger_folder_that_was_never_dumped(self):
        r = support.run("ledger_join.py", "join", "--statements", statements(("S1", "a b c d e f g")), "--ledger-dir", tempfile.mkdtemp(dir=support.SCRATCH), "--out", tempfile.mkdtemp(dir=support.SCRATCH))
        self.assertEqual(r.returncode, 2)


if __name__ == "__main__":
    unittest.main()
