"""The cutter reads five kinds of session record through one reader each: conformance, same output from the same conversation, refusals, detection,
a record with no times.

Run: python3 -m unittest discover -s tests/auditing-dropped-asks -p 'test_readers.py'
Fixtures: `fixtures/` holds one hand-written record per kind, line for line in the shape its documentation or source gives (made-up text); `formats.py`
writes one made-up conversation in every format. A generated record only shows the writer and the reader agree; the static ones are what each reader was written from.
"""
import support  # first: keeps the run out of the real log
import datetime
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

import formats
import test_ledger_join as joinfix

sys.path.insert(0, str(support.SCRIPTS))
import readers  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures"
WINDOW = ("--from", "2030-01-01T09:00:00Z", "--to", "2030-01-01T11:00:00Z")
STATIC = {
    "claude": (None, dict(user=7, lead=1, sent=4, candidate_statements=5), {}),
    "codex": ("codex_rollout.jsonl", dict(user=1, lead=1, sent=1, candidate_statements=1),
              {"codex:session_meta": 1, "codex:turn_context": 1, "codex:event_msg/task_started": 1, "codex:response_item/message": 3, "codex:response_item/function_call_output": 1, "codex:event_msg/token_count": 1}),
    "pi": ("pi_session.jsonl", dict(user=2, lead=2, sent=1, candidate_statements=2),
           {"pi:session": 1, "pi:system": 1, "pi:model_change": 1, "pi:toolResult": 1, "pi:label": 1}),
    "cursor": ("cursor_shape_b.jsonl", dict(user=1, lead=2, sent=1, candidate_statements=1), {"cursor:thinking": 1, "cursor:tool_result": 1}),
    "antigravity": ("antigravity_transcript.jsonl", dict(user=1, lead=2, sent=1, candidate_statements=1),
                    {"antigravity:replaced by a later line of the same step_index": 1, "antigravity:RUN_COMMAND": 1}),
}


def static(kind):
    name = STATIC[kind][0]
    return Path(support.session_record(Path(support.SCRATCH) / "claude-static.jsonl")) if name is None else FIX / name


def write(lines, name="record.jsonl"):
    d = Path(tempfile.mkdtemp(dir=support.SCRATCH))
    (d / name).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return d / name


def cut(record, *args):
    out = Path(tempfile.mkdtemp(dir=support.SCRATCH))
    return support.run("cut_window.py", record, out, *args), out


def window_of(out):
    return json.loads((out / "WINDOW.json").read_text())


def headings(out, stream):
    text = "".join(p.read_text() for p in sorted(out.glob(f"{stream}-*.md")))
    return re.findall(r"^## line (\d+) at (.+)$", text, re.M)


def shape(out):
    files = {p.name: re.sub(r"^## line \d+ at", "## line N at", p.read_text(), flags=re.M) for p in sorted(out.glob("*-*.md"))}
    statements = [{k: v for k, v in json.loads(l).items() if k not in ("id", "line")} for l in (out / "STATEMENTS.jsonl").read_text().splitlines()]
    w = window_of(out)
    return files, statements, {k: w[k] for k in ("user", "lead", "sent", "candidate_statements", "agent_reports", "excluded", "chunks", "from", "to")}


class ReaderConformanceTest(unittest.TestCase):
    def test_conform_every_reader_names_itself_claims_only_its_own_record_and_reads_entries_in_the_shared_shape(self):
        self.assertEqual(readers.KINDS, list(STATIC))
        for r in readers.READERS:
            with self.subTest(r.kind):
                self.assertTrue(r.kind and r.source)
                self.assertFalse(r.claims([]))
                path = static(r.kind)
                objs = [json.loads(l) for l in path.read_text().splitlines()]
                self.assertEqual([k.kind for k in readers.READERS if k.claims(objs)], [r.kind])
                entries = list(r.read(path))
                self.assertTrue(entries)
                last = 0
                for e in entries:
                    self.assertIn(e.kind, ("user", "agent", "tool", "injected", "other", "refused"))
                    self.assertIsInstance(e.line, int)
                    self.assertGreaterEqual(e.line, last)
                    last = e.line
                    self.assertTrue(e.time is None or isinstance(e.time, datetime.datetime))
                    if e.kind in ("user", "agent"):
                        self.assertTrue(e.text.strip())
                    if e.kind == "tool":
                        self.assertTrue(e.name and isinstance(e.args, dict))
                    if e.kind == "other":
                        self.assertTrue(e.label)
                self.assertEqual([e for e in entries if e.kind == "refused"], [])
                self.assertEqual(entries, list(r.read(path)))

    def test_conform_a_line_that_is_not_json_or_has_no_known_shape_is_refused_not_raised_and_the_next_line_is_read(self):
        for r in readers.READERS:
            with self.subTest(r.kind):
                good = static(r.kind).read_text().splitlines()
                path = write([good[0], "not json at all", "[1, 2]", "{}", '{"unrelated": true}', *good[1:]])
                entries = list(r.read(path))
                bad = {e.line: e.text for e in entries if e.kind == "refused"}
                self.assertEqual({k: v for k, v in bad.items() if k in (2, 3)}, {2: "not JSON", 3: "not a JSON object"})
                self.assertTrue({4, 5} <= set(bad), bad)
                self.assertTrue(any(e.line > 5 and e.kind != "refused" for e in entries))


    def test_conform_text_in_an_unlisted_place_is_an_entry_or_a_counted_label_and_a_time_in_the_wrong_form_is_refused(self):
        at = "2030-01-01T10:00:00Z"
        cases = [
            ("claude", {"type": "assistant", "timestamp": at, "message": {"content": "plain words"}}, ["agent"]),
            ("claude", {"type": "assistant", "timestamp": at, "message": {"content": [{"type": "thinking", "thinking": "made-up"}]}}, ["other:claude:thinking"]),
            ("claude", {"type": "user", "timestamp": at, "message": {"content": [{"type": "tool_result", "content": "made-up"}]}}, ["other:claude:tool_result"]),
            ("pi", {"type": "message", "id": "a", "parentId": None, "timestamp": at, "message": {"role": "assistant", "content": "plain words"}}, ["agent"]),
            ("pi", {"type": "message", "id": "a", "parentId": None, "timestamp": at, "message": {"role": "assistant", "content": [{"type": "thinking", "thinking": "made-up"}]}}, ["other:pi:thinking"]),
            ("antigravity", {"step_index": 1, "type": "RUN_COMMAND", "source": "MODEL", "created_at": at, "content": "made-up output", "tool_calls": [{"name": "x", "args": {}}]}, ["other:antigravity:RUN_COMMAND", "tool"]),
            ("claude", {"type": "assistant", "timestamp": at, "message": {"content": [{"type": "text", "text": 5}]}}, ["refused"]),
            ("claude", {"type": "user", "timestamp": at, "message": {"content": [{"type": "text", "text": 5}]}}, ["refused"]),
            ("claude", {"type": "user", "timestamp": at, "message": {"content": {"type": "text", "text": "made-up"}}}, ["refused"]),
            ("claude", {"type": "user", "timestamp": at, "message": {"content": [None]}}, ["refused"]),
            ("pi", {"type": "message", "id": "a", "parentId": None, "timestamp": at, "message": {"role": "user", "content": {"type": "text", "text": "made-up"}}}, ["refused"]),
            ("cursor", {"role": "assistant", "timestamp": 1893492000000, "message": {"content": {"type": "text", "text": "made-up"}}}, ["refused"]),
            ("pi", {"type": "message", "id": "a", "parentId": None, "timestamp": at, "message": {"role": "assistant", "content": ["bare words"]}}, ["agent"]),
            ("cursor", {"role": "user", "timestamp": 1893492000000, "message": {"content": [{"type": "image", "source": "made-up"}]}}, ["other:cursor:image"]),
            ("antigravity", {"step_index": 1, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": 1893492000000, "content": "made-up"}, ["refused"]),
        ]
        for kind, line, expected in cases:
            with self.subTest(kind=kind, expected=expected):
                entries = list(readers.by_kind(kind).read(write([json.dumps(line)])))
                self.assertEqual([e.kind + (":" + e.label if e.kind == "other" else "") for e in entries], expected)


class CutEveryKindTest(unittest.TestCase):
    def test_conform_each_kind_gives_the_counts_its_fixture_holds_with_times_in_order_and_names_what_it_left_out(self):
        for kind, (_, counts, left_out) in STATIC.items():
            with self.subTest(kind):
                args = WINDOW if kind != "claude" else ("--from", "2030-01-01T10:00:00Z", "--to", "2030-01-01T12:00:00Z")
                r, out = cut(static(kind), *args)
                self.assertEqual(r.returncode, 0, r.stderr)
                w = window_of(out)
                self.assertEqual({k: w[k] for k in counts}, counts)
                self.assertEqual((w["kind"], w["refused"], w["whole_session"]), (kind, {kind: 0}, False))
                if kind != "claude":
                    self.assertEqual(w["left_out"], left_out)
                for stream in ("user", "lead", "sent"):
                    times = [t for _, t in headings(out, stream)]
                    self.assertEqual(times, sorted(times))
                    self.assertTrue(all(re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", t) for t in times))
                self.assertEqual(len((out / "STATEMENTS.jsonl").read_text().splitlines()), counts["candidate_statements"])

    def test_same_conversation_in_each_format_gives_the_same_chunk_files_statements_and_counts(self):
        cuts = {}
        for kind in formats.WRITERS:
            r, out = cut(write(formats.lines(kind)), *WINDOW)
            self.assertEqual(r.returncode, 0, f"{kind}: {r.stderr}")
            self.assertEqual(window_of(out)["kind"], kind)
            cuts[kind] = shape(out)
        counts = cuts["claude"][2]
        self.assertEqual({k: counts[k] for k in formats.EXPECT}, formats.EXPECT)
        self.assertIn("LEDGER command", "".join(cuts["claude"][0].values()))
        self.assertIn("STARTED helper \"\" with this prompt:\nHelper brief", "".join(cuts["claude"][0].values()))
        for kind, got in cuts.items():
            with self.subTest(kind):
                self.assertEqual(got, cuts["claude"])


class RefusalTest(unittest.TestCase):
    UNKNOWN = {
        "claude": json.dumps({"type": "user", "timestamp": "no time", "message": {"role": "user", "content": "made-up words"}}),
        "codex": json.dumps({"timestamp": "2030-01-01T10:30:00Z", "type": "event_msg", "payload": {"type": "user_message"}}),
        "pi": json.dumps({"type": "message", "id": "x1", "parentId": None, "timestamp": "2030-01-01T10:30:00Z", "message": {"role": "robot", "content": "made-up"}}),
        "cursor": json.dumps({"role": "robot", "message": {"content": []}}),
        "antigravity": json.dumps({"step_index": 90, "type": "USER_INPUT", "source": "ROBOT", "created_at": "2030-01-01T10:30:00Z", "content": "made-up"}),
    }

    def test_refused_an_unknown_shape_is_named_by_line_the_rest_is_cut_and_the_summary_counts_it(self):
        for kind, (_, counts, _) in STATIC.items():
            with self.subTest(kind):
                good = static(kind).read_text().splitlines()
                path = write([*good[:2], "not json", *good[2:], self.UNKNOWN[kind]])
                args = WINDOW if kind != "claude" else ("--from", "2030-01-01T10:00:00Z", "--to", "2030-01-01T12:00:00Z")
                r, out = cut(path, *args)
                self.assertEqual(r.returncode, 0, r.stderr)
                w = window_of(out)
                self.assertEqual({k: w[k] for k in counts}, counts)
                self.assertEqual(w["refused"], {kind: 2})
                rows = [l.split("\t") for l in (out / "REFUSED.tsv").read_text().splitlines()]
                self.assertEqual(rows[0], ["line", "reason"])
                self.assertEqual([(r_[0], r_[1]) for r_ in rows[1:]], [("3", "not JSON"), (str(len(good) + 2), rows[2][1])])
                self.assertTrue(rows[2][1])
                self.assertIn("refused 2", r.stdout)
                self.assertIn("refused line 3 ", r.stderr)

    def test_refused_the_stderr_lists_ten_and_counts_the_rest_and_a_cut_again_into_the_folder_drops_the_old_refusals(self):
        good = static("pi").read_text().splitlines()
        out = Path(tempfile.mkdtemp(dir=support.SCRATCH))
        r = support.run("cut_window.py", write([*good, *["not json"] * 12]), out, *WINDOW)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stderr.count("cut_window.py: refused line "), 10)
        self.assertEqual(len((out / "REFUSED.tsv").read_text().splitlines()), 13)
        r = support.run("cut_window.py", static("pi"), out, *WINDOW)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse((out / "REFUSED.tsv").exists())

    def test_refused_a_file_where_every_line_is_refused_is_a_format_not_understood_exit_2(self):
        for kind in readers.KINDS:
            with self.subTest(kind):
                r, _ = cut(write(["not json", "[]"]), "--kind", kind, *WINDOW)
                self.assertEqual(r.returncode, 2)
                self.assertIn("was not understood", r.stderr)
                self.assertIn("line 1", r.stderr)

    def test_run_log_line_carries_the_kind_the_refused_count_and_whole_session(self):
        good = static("codex").read_text().splitlines()
        before = len(support.log_lines())
        cut(write([*good, "not json"]), *WINDOW)
        cut(write(formats.lines("cursor")), "--whole-session")
        mine = support.log_lines()[before:]
        self.assertEqual([(l["script"], l["kind"], l["refused"], l["whole_session"]) for l in mine], [("cut_window.py", "codex", 1, False), ("cut_window.py", "cursor", 0, True)])


class DetectTest(unittest.TestCase):
    def test_detect_an_override_is_obeyed_even_when_it_is_the_wrong_reader(self):
        r, out = cut(static("pi"), "--whole-session", "--kind", "codex")
        self.assertEqual(r.returncode, 2)
        self.assertIn("was not understood", r.stderr)

    def test_detect_a_file_of_no_known_kind_a_double_claim_and_the_named_unreadable_files_are_refused_exit_2_with_the_kinds_listed(self):
        both = write([static("codex").read_text().splitlines()[0], static("antigravity").read_text().splitlines()[0]])
        zst, pb = write(["x"], "rollout.jsonl.zst"), write(["x"], "abc.pb")
        cases = [("plain text", write(["hello", "world"]), "of no known kind"), ("empty", write([]), "of no known kind"),
                 ("json of no kind", write(['{"a": 1}']), "of no known kind"), ("two kinds", both, "more than one reader (codex, antigravity)"),
                 ("compressed Codex", zst, "zstd -d"), ("Antigravity protobuf", pb, "transcript.jsonl")]
        for name, path, why in cases:
            with self.subTest(name):
                r, out = cut(path, "--whole-session")
                self.assertEqual(r.returncode, 2, r.stdout)
                self.assertIn(why, r.stderr)
                self.assertIn("Known kinds: claude, codex, pi, cursor, antigravity", r.stderr)
                self.assertFalse(out.glob("*") and any(out.iterdir()))
        r, out = cut(both, "--whole-session", "--kind", "antigravity")
        self.assertEqual((r.returncode, window_of(out)["kind"]), (0, "antigravity"))
        r, _ = cut(both, "--whole-session", "--kind", "gemini")
        self.assertEqual(r.returncode, 2)
        self.assertIn("Known kinds: claude, codex", r.stderr)


class UntimedTest(unittest.TestCase):
    def test_untimed_a_record_with_no_times_is_refused_for_a_window_and_cut_whole_with_no_time_in_every_heading_and_statement(self):
        r, out = cut(FIX / "cursor_shape_a.jsonl", *WINDOW)
        self.assertEqual(r.returncode, 2)
        self.assertIn("has 5 entries with no time", r.stderr)
        self.assertIn("--whole-session", r.stderr)
        self.assertEqual(list(out.iterdir()), [])
        r, out = cut(FIX / "cursor_shape_a.jsonl", "--whole-session")
        self.assertEqual(r.returncode, 0, r.stderr)
        w = window_of(out)
        self.assertEqual((w["user"], w["lead"], w["sent"], w["whole_session"], w["from"]), (1, 2, 1, True, "whole session"))
        self.assertEqual({t for stream in ("user", "lead", "sent") for _, t in headings(out, stream)}, {"no time"})
        rows = [json.loads(l) for l in (out / "STATEMENTS.jsonl").read_text().splitlines()]
        self.assertEqual([x["time"] for x in rows], ["no time"])
        self.assertIn("window whole session", (out / "user-001.md").read_text())
        ledger = support.fake_executable(Path(support.SCRATCH) / "fake-ledger-readers", joinfix.FAKE_LEDGER)
        dump = Path(tempfile.mkdtemp(dir=support.SCRATCH))
        self.assertEqual(support.run("ledger_join.py", "dump", dump, "--ledger", ledger).returncode, 0)
        joined = support.run("ledger_join.py", "join", "--statements", out / "STATEMENTS.jsonl", "--ledger-dir", dump, "--out", dump)
        self.assertEqual(joined.returncode, 0, joined.stderr)

    def test_untimed_a_record_with_times_cut_whole_keeps_its_times_and_a_window_flag_clashes(self):
        r, out = cut(static("pi"), "--whole-session")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(headings(out, "user")[0][1], "2030-01-01T10:00:02Z")
        r, _ = cut(static("pi"), "--whole-session", *WINDOW)
        self.assertEqual(r.returncode, 2)


class ClaudeUnchangedTest(unittest.TestCase):
    ONE_SOURCE_DIGEST = "dd0585b9b2460ab4e4c4cbcd35b7d549a6045c8e0671c06c889f4ac1d37df7a7"

    def test_claude_output_for_the_existing_fixture_is_what_the_one_source_cutter_wrote(self):
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import claude_digest
        self.assertEqual(claude_digest.digest(), self.ONE_SOURCE_DIGEST)


if __name__ == "__main__":
    unittest.main()
