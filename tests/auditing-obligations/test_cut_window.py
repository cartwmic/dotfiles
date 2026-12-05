"""cut_window.py cuts a made-up Claude Code record: the window, the three streams, the candidate statements, the refusals.

Run: python3 tests/auditing-obligations/test_cut_window.py
"""
import support  # first: keeps the run out of the real log
import json
import re
import tempfile
import unittest
from pathlib import Path

END = "2030-01-01T12:00:00Z"
START = "2030-01-01T10:00:00Z"


def cut(record, *args):
    out = tempfile.mkdtemp(dir=support.SCRATCH)
    return support.run("cut_window.py", record, out, *args), Path(out)


def lines_in(out, stream):
    text = "".join(p.read_text() for p in sorted(out.glob(f"{stream}-*.md")))
    return [int(n) for n in re.findall(r"^## line (\d+) at", text, re.M)]


class CutWindowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.record = support.session_record(Path(support.SCRATCH) / "record.jsonl")

    def test_every_spelling_of_the_same_window_cuts_the_same_turns_and_the_edges_follow_the_half_open_rule(self):
        spellings = [("2030-01-01T10:00Z", "2030-01-01T12:00Z"), ("2030-01-01T10:00:00+00:00", "2030-01-01T12:00:00.000Z"),
                     ("2030-01-01T10:00:00", "2030-01-01T12:00:00"), ("2030-01-01T03:00-07:00", "2030-01-01T05:00-07:00")]
        for t0, t1 in spellings:
            with self.subTest(window=(t0, t1)):
                r, out = cut(self.record, "--from", t0, "--to", t1)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(lines_in(out, "user"), [2, 9, 10, 11, 12, 12, 13])
                self.assertEqual(lines_in(out, "lead"), [3])
                self.assertEqual(json.loads((out / "WINDOW.json").read_text())["from"], START)

    def test_hours_before_an_end_is_the_same_window_as_the_two_times(self):
        r, out = cut(self.record, "--hours", "2", "--end", "2030-01-01T12:00Z")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((json.loads((out / "WINDOW.json").read_text())["from"], lines_in(out, "user")), (START, [2, 9, 10, 11, 12, 12, 13]))

    def test_streams_hold_what_each_names_and_injected_turns_are_counted_and_left_out(self):
        r, out = cut(self.record, "--from", START, "--to", END)
        sent = "".join(p.read_text() for p in out.glob("sent-*.md"))
        self.assertEqual(lines_in(out, "sent"), [4, 4, 4])
        self.assertIn("SENT to thread thread-1", sent)
        self.assertIn("Child brief: move the export first.", sent)
        self.assertIn("Helper note: keep the export first.", sent)
        self.assertNotIn("ledger decide", sent)  # the retired ledger is not a source: its commands are not cut
        self.assertNotIn("ls -la", sent)
        window = json.loads((out / "WINDOW.json").read_text())
        self.assertEqual((window["excluded"], window["agent_reports"]), (2, 2))
        self.assertNotIn("injected skill text", "".join(p.read_text() for p in out.glob("user-*.md")))

    def test_candidate_statements_are_the_owner_turns_and_an_agent_prefix_moves_one_out(self):
        r, out = cut(self.record, "--from", START, "--to", END)
        rows = [json.loads(l) for l in (out / "STATEMENTS.jsonl").read_text().splitlines()]
        self.assertEqual([x["id"] for x in rows], ["S2", "S10", "S12-1", "S12-2", "S13"])
        self.assertEqual(rows[0]["text"], support.OWNER_LONG)
        r, out = cut(self.record, "--from", START, "--to", END, "--agent-prefix", "Reviewer note")
        self.assertEqual([json.loads(l)["id"] for l in (out / "STATEMENTS.jsonl").read_text().splitlines()], ["S2", "S10", "S12-1", "S12-2"])

    def test_a_large_turn_is_split_into_chunks_with_no_text_lost_and_no_line_over_the_wrap_limit(self):
        big = "qrs " * 40000 + "z" * 4000
        path = Path(support.SCRATCH) / "big.jsonl"
        path.write_text(support.turn("user", "2030-01-01T10:30:00.000Z", big) + "\n")
        r, out = cut(path, "--from", START, "--to", END)
        chunks = sorted(out.glob("user-*.md"))
        self.assertGreater(len(chunks), 3)
        body = "".join(c.read_text() for c in chunks)
        self.assertEqual((body.count("q"), body.count("z")), (40000, 4000))
        self.assertLessEqual(max(len(l) for l in body.splitlines()), 1500)
        self.assertLess(max(len(c.read_text()) for c in chunks), 46000)

    def test_refusals(self):
        unknown = Path(support.SCRATCH) / "unknown.jsonl"
        unknown.write_text(json.dumps({"timestamp": "2030-01-01T10:30:00Z", "kind": "made-up", "payload": {"kind": "message"}}) + "\n")
        cases = [("a record of no known kind (the Codex record is read now: test_readers.py)", [unknown, "--from", START, "--to", END], 2, "no known kind"),
                 ("an empty window", [self.record, "--from", END, "--to", START], 2, "empty"),
                 ("no window", [self.record], 2, "--from"),
                 ("a window with nothing in it", [self.record, "--from", "2031-01-01T00:00Z", "--to", "2031-01-02T00:00Z"], 1, "")]
        for name, args, code, word in cases:
            with self.subTest(name):
                r, _ = cut(*args)
                self.assertEqual(r.returncode, code, r.stdout + r.stderr)
                self.assertIn(word, r.stderr)

    def test_a_cut_again_into_the_same_folder_replaces_the_earlier_cut_whole_and_keeps_other_files(self):
        _, out = cut(self.record, "--from", START, "--to", END)
        (out / "REGISTER.tsv").write_text("kept")
        again = support.run("cut_window.py", self.record, out, "--from", "2030-01-01T10:06:00Z", "--to", END)
        self.assertEqual(again.returncode, 0, again.stderr)
        _, fresh = cut(self.record, "--from", "2030-01-01T10:06:00Z", "--to", END)
        for p in (out, fresh):
            window = json.loads((p / "WINDOW.json").read_text())
            window.pop("cut_at")
            (p / "WINDOW.json").write_text(json.dumps(window))
        self.assertEqual((out / "REGISTER.tsv").read_text(), "kept")
        (out / "REGISTER.tsv").unlink()
        self.assertEqual({p.name: p.read_text() for p in out.iterdir()}, {p.name: p.read_text() for p in fresh.iterdir()})


if __name__ == "__main__":
    unittest.main()
