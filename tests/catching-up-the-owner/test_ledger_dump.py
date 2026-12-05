"""ledger_dump.py against a made-up ledger: it saves every kind with the time it was read, and refuses when there is no ledger.

Run: python3 tests/catching-up-the-owner/test_ledger_dump.py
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


class LedgerDumpTest(unittest.TestCase):
    def test_dump_saves_every_kind_and_the_time_it_was_read_and_refuses_when_there_is_no_ledger(self):
        fake = support.fake_executable(Path(support.SCRATCH) / "fake-ledger", FAKE_LEDGER)
        d = Path(tempfile.mkdtemp(dir=support.SCRATCH))
        r = support.run("ledger_dump.py", d, "--ledger", fake)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual({k: len(json.loads((d / f"{k}.json").read_text())) for k in ROWS}, {k: len(v) for k, v in ROWS.items()})
        self.assertRegex((d / "READ-AT.txt").read_text(), r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\n$")
        r = support.run("ledger_dump.py", d, "--ledger", "no-such-ledger-command")
        self.assertEqual(r.returncode, 2)
        self.assertIn("no ledger command", r.stderr)

    def test_a_ledger_that_prints_no_json_list_is_refused(self):
        bad = support.fake_executable(Path(support.SCRATCH) / "bad-ledger", "echo not-json\n")
        r = support.run("ledger_dump.py", tempfile.mkdtemp(dir=support.SCRATCH), "--ledger", bad)
        self.assertEqual(r.returncode, 2)


if __name__ == "__main__":
    unittest.main()
