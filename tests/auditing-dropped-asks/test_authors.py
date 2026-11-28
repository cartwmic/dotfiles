"""Who wrote a user turn: the cutter's author per statement, from a made-up T3 store. All text and ids are made up."""
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import support  # noqa: E402
import formats  # noqa: E402
from test_count_register import COUNTS, LIVE, check, make  # noqa: E402

sys.path.insert(0, str(support.SCRIPTS))
import readers  # noqa: E402

WINDOW = ("--from", "2030-01-01T09:00:00Z", "--to", "2030-01-01T11:00:00Z")
THREAD = "thread-1"
QUOTE_LINK = "[Assistant quote](t3-citation://v1/env/thread-1/message-9)"
QUOTE_TURN = "[assistant-quote-1] should the kit workflows go?\n\n<assistant_citations>\nThe following excerpts are quoted.\n[{\"id\": \"assistant-quote-1\"}]\n</assistant_citations>"


def new_dir():
    return Path(tempfile.mkdtemp(dir=support.SCRATCH))


def store(rows, columns="message_id, thread_id, role, created_at, payload_json", table="orchestration_v2_projection_messages"):
    home = new_dir()
    (home / "userdata").mkdir()
    db = sqlite3.connect(home / "userdata" / "statev2.sqlite")
    db.execute(f"create table {table} ({columns})")
    for n, (thread, at, by, text) in enumerate(rows):
        if "payload_json" in columns:
            db.execute(f"insert into {table} values (?, ?, 'user', ?, ?)", (f"m{n}", thread, at, json.dumps({"createdBy": by, "text": text})))
        else:
            db.execute(f"insert into {table} values (?, ?, 'user', ?)", (f"m{n}", thread, at))
    db.commit()
    db.close()
    return home


def record(turns):
    path = new_dir() / "record.jsonl"
    path.write_text("\n".join(support.turn("user", at, text) for at, text in turns) + "\n", encoding="utf-8")
    return path


def cut(rec, *args):
    out = new_dir()
    r = support.run("cut_window.py", rec, out, *WINDOW, *args)
    return r, out


def authors_of(out):
    return [json.loads(l)["author"] for l in (out / "STATEMENTS.jsonl").read_text().splitlines()]


def window_of(out):
    return json.loads((out / "WINDOW.json").read_text())


class AuthorsTest(unittest.TestCase):
    def test_authors_cut_splits_owner_agent_and_cannot_tell_from_one_record(self):
        rec = record([("2030-01-01T10:00:05.000Z", "Please move the export first"), ("2030-01-01T10:01:05.000Z", "Builder report: the export moved"), ("2030-01-01T10:02:05.000Z", "Nobody stored this turn")])
        home = store([(THREAD, "2030-01-01T10:00:04.000Z", "user", "Please move the export first"), (THREAD, "2030-01-01T10:01:04.000Z", "agent", "Builder report: the export moved")])
        r, out = cut(rec, "--t3-thread", THREAD, "--t3-home", home)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(authors_of(out), ["owner", "agent", "cannot_tell"])
        w = window_of(out)
        self.assertEqual((w["authors"], w["agent_reports"], w["authors_source"]), ({"owner": 1, "agent": 1, "cannot_tell": 1}, 1, f"t3:{THREAD}"))
        self.assertIn("authors: owner 1, agent 1, cannot tell 1", r.stdout)
        chunk = (out / "user-001.md").read_text()
        self.assertEqual([l for l in chunk.splitlines() if l.startswith("[written by")], ["[written by: owner]", "[written by: agent]", "[written by: cannot tell]"])

    def test_authors_no_source_makes_every_unmarked_turn_cannot_tell_for_each_kind_and_a_marked_turn_stays_an_agent(self):
        for kind in readers.KINDS:
            with self.subTest(kind):
                path = new_dir() / "record.jsonl"
                path.write_text("\n".join(formats.lines(kind)) + "\n", encoding="utf-8")
                out = new_dir()
                r = support.run("cut_window.py", path, out, "--whole-session")
                self.assertEqual(r.returncode, 0, r.stderr)
                w = window_of(out)
                self.assertEqual((w["authors"]["owner"], w["authors"]["cannot_tell"], w["authors_source"]), (0, w["candidate_statements"], "none"))
                self.assertEqual(set(authors_of(out)), {"cannot_tell"})
        rec = new_dir() / "record.jsonl"
        rec.write_text(support.turn("user", "2030-01-01T10:00:05.000Z", "Delegated task node:1 finished") + "\n" + support.turn("user", "2030-01-01T10:01:05.000Z", "Please move the export first") + "\n")
        r, out = cut(rec)
        self.assertEqual((authors_of(out), window_of(out)["agent_reports"]), (["cannot_tell"], 1))

    def test_authors_match_is_by_exact_text_once_in_time_order_and_a_disagreement_is_cannot_tell(self):
        cases = {
            "an owner's quote of an assistant reply matches through its citation markup": (
                [("10:00:10", QUOTE_TURN)], [("10:00:09", "user", f"{QUOTE_LINK} should the kit workflows go?")], ["owner"]),
            "two turns with the same text take two messages, in time order": (
                [("10:00:10", "continue"), ("10:05:10", "continue")], [("10:00:09", "user", "continue"), ("10:05:09", "user", "continue")], ["owner", "owner"]),
            "a message is never used twice": (
                [("10:00:10", "continue"), ("10:05:10", "continue")], [("10:00:09", "user", "continue")], ["owner", "cannot_tell"]),
            "a message time with no zone is read as UTC": (
                [("10:00:10", "continue")], [("10:00:09.000", "user", "continue")], ["owner"]),
            "a message created one second after the turn is not used for it": (
                [("10:00:10", "continue")], [("10:00:11", "user", "continue")], ["cannot_tell"]),
            "same text from two authors that no turn has used yet is not guessed": (
                [("10:30:10", "continue")], [("09:00:00", "user", "continue"), ("10:30:09", "agent", "continue")], ["cannot_tell"]),
            "an earlier turn outside the window takes its own message first": (
                [("08:00:10", "continue"), ("10:30:10", "continue")], [("08:00:09", "user", "continue"), ("10:30:09", "agent", "continue")], ["agent"]),
            "text that differs by one word does not match": (
                [("10:00:10", "move the export first")], [("10:00:09", "user", "move the export last")], ["cannot_tell"]),
        }
        for name, (turns, messages, want) in cases.items():
            with self.subTest(name):
                rec = record([(f"2030-01-01T{at}.000Z", text) for at, text in turns])
                home = store([(THREAD, f"2030-01-01T{at}" + (".000Z" if len(at) == 8 else ""), by, text) for at, by, text in messages])
                r, out = cut(rec, "--t3-thread", THREAD, "--t3-home", home)
                self.assertEqual((r.returncode, authors_of(out)), (0, want), r.stderr)

    def test_authors_unusable_store_gives_cannot_tell_and_one_loud_line(self):
        rec = record([("2030-01-01T10:00:05.000Z", "Please move the export first")])
        good = [(THREAD, "2030-01-01T10:00:04.000Z", "user", "Please move the export first")]
        notdb = new_dir()
        (notdb / "userdata").mkdir()
        (notdb / "userdata" / "statev2.sqlite").write_text("not a database")
        big = store([(THREAD, "2030-01-01T09:00:00.000Z", "user", f"filler {n}") for n in range(3000)])
        cases = {
            "no store file": (new_dir(), [], "no T3 store"),
            "a file that is not a database": (notdb, [], "could not be read"),
            "no messages table": (store(good, table="something_else"), [], "no such table"),
            "a table without payload_json": (store(good, columns="message_id, thread_id, role, created_at"), [], "no such column"),
            "a payload with no createdBy": (store([(THREAD, "2030-01-01T10:00:04.000Z", "user", "x")]), [], "createdBy"),
            "a payload whose text is not a string": (store(good), [], "text"),
            "a message time that is not a time": (store(good), [], "created_at"),
            "no messages for the thread": (store([("other-thread", "2030-01-01T10:00:04.000Z", "user", "x")]), [], "no user messages for thread"),
            "a query past the time limit": (big, ["--t3-timeout", "0"], "time limit"),
        }
        for name, (home, extra, why) in cases.items():
            with self.subTest(name):
                db = home / "userdata" / "statev2.sqlite"
                change = {"a payload with no createdBy": "payload_json = '{\"text\": \"x\"}'",
                          "a payload whose text is not a string": "payload_json = '{\"createdBy\": \"user\", \"text\": 7}'",
                          "a message time that is not a time": "created_at = NULL"}.get(name)
                if change:
                    c = sqlite3.connect(db)
                    c.execute("update orchestration_v2_projection_messages set " + change)
                    c.commit()
                    c.close()
                r, out = cut(rec, "--t3-thread", THREAD, "--t3-home", home, *extra)
                self.assertEqual((r.returncode, authors_of(out)), (0, ["cannot_tell"]), r.stderr)
                self.assertEqual(sum("no author can be read" in l for l in r.stderr.splitlines()), 1, r.stderr)
                self.assertIn(why, r.stderr)
                self.assertIn(why, window_of(out)["authors_error"])

    def test_authors_the_store_folder_is_t3_home_from_the_environment_when_no_option_is_given(self):
        rec = record([("2030-01-01T10:00:05.000Z", "Please move the export first")])
        home = store([(THREAD, "2030-01-01T10:00:04.000Z", "user", "Please move the export first")])
        out = new_dir()
        r = support.run("cut_window.py", rec, out, *WINDOW, "--t3-thread", THREAD, env={"T3CODE_HOME": str(home)})
        self.assertEqual((r.returncode, authors_of(out)), (0, ["owner"]), r.stderr)

    def test_authors_join_counts_only_the_owner_and_shows_the_others_apart_and_the_register_check_agrees(self):
        ledger = new_dir()
        for kind, rows in {"asks": [{"id": 1, "summary": "move the export job before the report job starts"}], "decisions": [], "owed": [], "grants": []}.items():
            (ledger / f"{kind}.json").write_text(json.dumps(rows))
        (ledger / "READ-AT.txt").write_text("2030-01-01T12:00:00Z\n")
        said = "please move the export job before the report job starts"
        other = "rename the weekly archive folder to something shorter before Friday"
        rows = [("S1", said, "owner"), ("S2", other, "owner"), ("S3", said, "agent"), ("S4", other, "agent"), ("S5", other, "cannot_tell"), ("S6", said, "cannot_tell"), ("S7", other, None)]
        path = new_dir() / "s.jsonl"
        path.write_text("\n".join(json.dumps({"id": i, "time": "t", "text": t, **({"author": a} if a else {})}) for i, t, a in rows) + "\n")
        out = new_dir()
        r = support.run("ledger_join.py", "join", "--statements", path, "--ledger-dir", ledger, "--out", out)
        self.assertEqual(r.stdout.strip(), "Join: statements=3 joinable=3 linked=1 unlinked=2 short=0 agent=2 cannot_tell=2 cannot_tell_unlinked=1", r.stderr)
        table = [l.split("\t") for l in (out / "JOIN.tsv").read_text().splitlines()]
        self.assertEqual(table[0][7], "author")
        self.assertEqual([(c[0], c[3], c[7]) for c in table[1:]], [("S1", "linked", "owner"), ("S2", "unlinked", "owner"), ("S3", "linked", "agent"), ("S4", "unlinked", "agent"), ("S5", "unlinked", "cannot_tell"), ("S6", "linked", "cannot_tell"), ("S7", "unlinked", "owner")])
        line = r.stdout.strip()
        d = make(report=f"{COUNTS}\n{line}\n{LIVE}\n", one_page=f"{COUNTS}\n{line}\n\nSeven plain words.\n", join=(out / "JOIN.tsv").read_text())
        c = check(d)
        self.assertEqual((c.returncode, c.stdout.strip().splitlines()[1]), (0, line), c.stdout + c.stderr)

    def test_authors_join_refuses_an_author_that_is_not_owner_agent_or_cannot_tell(self):
        ledger = new_dir()
        for kind in ("asks", "decisions", "owed", "grants"):
            (ledger / f"{kind}.json").write_text("[]")
        (ledger / "READ-AT.txt").write_text("2030-01-01T12:00:00Z\n")
        path = new_dir() / "s.jsonl"
        path.write_text(json.dumps({"id": "S1", "time": "t", "text": "move the export job first", "author": "cannot tell"}) + "\n")
        r = support.run("ledger_join.py", "join", "--statements", path, "--ledger-dir", ledger, "--out", new_dir())
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("author must be owner, agent or cannot_tell", r.stderr)

    def test_authors_reference_says_what_each_kinds_record_holds_about_who_wrote_a_turn(self):
        text = (support.SKILL / "references" / "sources.md").read_text()
        section = text.split("## Who wrote a user turn", 1)[1]
        for kind in readers.KINDS:
            with self.subTest(kind):
                self.assertRegex(section, rf"(?m)^- \*\*{kind}\*\*")
        self.assertIn("orchestration_v2_projection_messages", section)


if __name__ == "__main__":
    unittest.main()
