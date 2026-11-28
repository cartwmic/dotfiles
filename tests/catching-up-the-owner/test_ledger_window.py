"""ledger_window.py on a made-up saved ledger: the rows of one workstream that changed inside a window.

Run: python3 -m unittest discover -s tests/catching-up-the-owner -p 'test_ledger_window.py'
"""
import support  # first: keeps the run out of the real logs
import json
import unittest

WS = "Export work"
IN, BEFORE, AFTER = "2030-01-01T10:{}:00.000Z", "2030-01-01T09:{}:00.000Z", "2030-01-01T12:{}:00.000Z"
LEDGER = {
    "asks": [
        {"id": 1, "workstream": WS, "summary": "Export order", "state": "answered", "at": IN.format("05"), "revised_at": IN.format("05"), "answered_at": IN.format("20"), "closed_at": None},
        {"id": 2, "workstream": WS, "summary": "Report colours", "state": "closed", "at": BEFORE.format("00"), "revised_at": IN.format("30"), "answered_at": BEFORE.format("30"), "closed_at": IN.format("40")},
        {"id": 3, "workstream": "Other work", "summary": "Not ours", "state": "open", "at": IN.format("06"), "revised_at": IN.format("06"), "answered_at": None, "closed_at": None},
        {"id": 4, "workstream": WS, "summary": "Too late", "state": "open", "at": AFTER.format("00"), "revised_at": AFTER.format("00"), "answered_at": None, "closed_at": None},
        {"id": 5, "workstream": WS, "summary": "Opens on the first second", "state": "open", "at": "2030-01-01T10:00:00.000Z", "revised_at": "2030-01-01T10:00:00.000Z", "answered_at": None, "closed_at": None},
    ],
    "decisions": [
        {"id": 11, "workstream": WS, "summary": "Run the export first", "at": IN.format("15")},
        {"id": 12, "workstream": WS, "summary": "Too late", "at": AFTER.format("00")},
        {"id": 13, "workstream": "Other work", "summary": "Not ours", "at": IN.format("16")},
        {"id": 14, "workstream": WS, "summary": "Opens on the end second", "at": "2030-01-01T11:00:00.000Z"},
        {"id": 15, "workstream": WS, "summary": "Taken back in the window", "at": BEFORE.format("20"), "voided_at": IN.format("25")},
        {"id": 16, "workstream": WS, "summary": "Made and taken back in the window", "at": IN.format("35"), "voided_at": IN.format("45")},
    ],
    "owed": [
        {"id": 21, "workstream": WS, "what": "Tell him the order changed", "state": "open", "at": IN.format("07"), "updated_at": None},
        {"id": 22, "workstream": WS, "what": "Send the report", "state": "done", "at": BEFORE.format("10"), "updated_at": IN.format("50")},
        {"id": 23, "workstream": None, "what": "No workstream", "state": "open", "at": IN.format("08"), "updated_at": None},
    ],
}
EXPECT = [
    ("2030-01-01T10:00:00.000Z", "asks", "opened", "5"),
    ("2030-01-01T10:05:00.000Z", "asks", "opened", "1"),
    ("2030-01-01T10:07:00.000Z", "owed", "opened", "21"),
    ("2030-01-01T10:15:00.000Z", "decisions", "decided", "11"),
    ("2030-01-01T10:20:00.000Z", "asks", "answered", "1"),
    ("2030-01-01T10:25:00.000Z", "decisions", "voided", "15"),
    ("2030-01-01T10:30:00.000Z", "asks", "revised", "2"),
    ("2030-01-01T10:35:00.000Z", "decisions", "decided", "16"),
    ("2030-01-01T10:40:00.000Z", "asks", "closed", "2"),
    ("2030-01-01T10:45:00.000Z", "decisions", "voided", "16"),
    ("2030-01-01T10:50:00.000Z", "owed", "closed", "22"),
]


def saved_ledger():
    d = support.scratch_dir()
    for kind, rows in LEDGER.items():
        (d / f"{kind}.json").write_text(json.dumps(rows))
    (d / "READ-AT.txt").write_text("2030-01-01T11:30:00Z\n")
    return d


class LedgerWindowTest(unittest.TestCase):
    def test_lists_the_events_of_one_workstream_inside_the_window_and_counts_owed_rows_with_no_workstream(self):
        d, out = saved_ledger(), support.scratch_dir() / "rows.tsv"
        r = support.run("ledger_window.py", "--ledger-dir", d, "--workstream", WS, "--from", "2030-01-01T10:00:00Z", "--to", "2030-01-01T11:00:00Z", "--out", out)
        self.assertEqual(r.returncode, 0, r.stderr)
        rows = [l.split("\t") for l in out.read_text().splitlines()]
        self.assertEqual(rows[0], ["time", "kind", "event", "id", "state", "summary"])
        self.assertEqual([tuple(x[:4]) for x in rows[1:]], EXPECT)
        self.assertEqual(rows[2][5], "Export order")
        self.assertEqual(next(x[4] for x in rows if x[2:4] == ["decided", "16"]), "voided")
        self.assertEqual(next(x[4] for x in rows if x[2:4] == ["decided", "11"]), "")
        self.assertIn("ledger read at 2030-01-01T11:30:00Z; 11 events", r.stdout)
        self.assertIn("owed rows opened with no workstream: 1", r.stdout)

    def test_a_ledger_folder_that_was_never_saved_is_refused_with_exit_2(self):
        r = support.run("ledger_window.py", "--ledger-dir", support.scratch_dir(), "--workstream", WS, "--from", "2030-01-01T10:00:00Z", "--to", "2030-01-01T11:00:00Z", "--out", support.scratch_dir() / "rows.tsv")
        self.assertEqual(r.returncode, 2)


if __name__ == "__main__":
    unittest.main()
