#!/usr/bin/env python3
"""plan-record against a scratch T3 store, where each refusal is one change to a complete record, and its page-reading rules on their own.

    python3 tests/plan-record/test_plan_record.py
"""
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
import inproc  # noqa: E402
import plan_record_fixture as fx  # noqa: E402

SCRIPT = REPO / "dot_local/bin/executable_plan-record"
ALL = {fx.MOVE: "in: the first line", fx.COLOUR: "out: Colours on the dashboard", fx.THANKS: "no ask: a thank you"}


def plan_record():
    """The command as a module, to test its rules on their own."""
    loader = importlib.machinery.SourceFileLoader("plan_record", str(SCRIPT))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("plan_record", loader))
    loader.exec_module(module)
    return module


class ReadingThePage(unittest.TestCase):
    """The pure rules, one case a line: what a reader sees of a page, and when a page has an item."""
    @classmethod
    def setUpClass(cls):
        cls.rules = plan_record()

    def test_markdown_marks_are_dropped_and_other_stars_and_underscores_stay(self):
        for written, seen in (("`a_b`", "a_b"), ("``*.log``", "*.log"), ("*one* and _two_", "one and two"), ("**one** and __two__", "one and two"), ("***both***", "both"),
                              ("api_key.json", "api_key.json"), ("*.log and *.txt", "*.log and *.txt"), ("a_b_c", "a_b_c"), ("2 * 3 * 4", "2 * 3 * 4"), ("`*not* marks`", "*not* marks")):
            with self.subTest(written=written):
                self.assertEqual(self.rules.unmarked(written), seen)

    def test_a_page_has_an_item_only_whole_and_letter_for_letter(self):
        for page, item in (("the old job.", "the old job"), ("the old job.", "old\n  job"), ("(api_key.json)", "api_key.json"), ("*.log, more", "*.log"), ("Delete .env.", ".env")):
            with self.subTest(page=page, has=item):
                self.assertTrue(self.rules.shows((page,), item))
        for page, item in (("api_key.json", "key.json"), ("api-key.json", "key.json"), ("apikey.json", "api_key.json"), (".env", "env"), ("*.log", ".log"), ("key.json.bak", "key.json"),
                           ("a/key.json", "key.json"), ("Old job", "old job"), ("jobs", "job")):
            with self.subTest(page=page, lacks=item):
                self.assertFalse(self.rules.shows((page,), item))
        self.assertTrue(self.rules.shows(("one", "two"), "two"), "either reading of a Markdown page will do")

    def test_an_html_page_reads_as_its_visible_text(self):
        with tempfile.TemporaryDirectory(prefix="plan-record-") as folder:
            page = Path(folder) / "plan.html"
            for written, seen in (("<p>one<br>two</p>", "one two"), ("<b>api</b>_key", "api_key"), ("a &amp; b", "a & b"), ("a<!-- no -->b", "ab"), ("<style>no</style>a", "a"),
                                  ('<p title="x > y">a</p>', "a"), ("1 < 2 and 3 > 2", "1 < 2 and 3 > 2")):
                with self.subTest(written=written):
                    page.write_text(written, encoding="utf-8")
                    self.assertEqual(self.rules.page_texts(str(page)), (seen,))


class PlanRecord(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="plan-record-")
        self.addCleanup(scratch.cleanup)
        self.tmp = Path(scratch.name)
        self.log = self.tmp / "state/agent-ops/plan-record.jsonl"
        self.home = fx.store(self.tmp / "t3")

    def run_cmd(self, *args, home=None, real=False):
        env = {**os.environ, "XDG_STATE_HOME": str(self.tmp / "state"), "T3CODE_HOME": str(home or self.home)}
        if real:
            return subprocess.run([str(SCRIPT), *map(str, args)], capture_output=True, text=True, env=env, timeout=120)
        return inproc.run(SCRIPT, *map(str, args), env=env, timeout=120, isolated=False, bytecode=False)

    def check(self, home=None, **changes):
        return self.run_cmd("check", fx.record(self.tmp / "plan", **changes), home=home)

    def refused(self, *faults, **changes):
        r = self.check(**changes)
        self.assertEqual((r.returncode, r.stdout), (1, ""), r.stderr)
        for fault in faults:
            self.assertIn(fault, r.stderr)
        self.assertEqual(r.stderr.count("\n- "), len(faults), r.stderr)
        return r

    def rows(self):
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def test_a_complete_record_passes_with_one_summary_line_and_one_log_row_without_text(self):
        r = self.run_cmd("check", fx.record(self.tmp / "plan"), "--caller", "someone", real=True)
        self.assertEqual((r.returncode, r.stdout), (0, fx.SUMMARY + "\n"), r.stderr)
        row, = self.rows()
        self.assertLessEqual({"ts", "duration_ms"}, set(row))
        self.assertEqual({k: v for k, v in row.items() if k not in ("ts", "duration_ms")},
                         {"command": "check", "caller": "someone", "outcome": "ok", "exit": 0, "messages": 3, "unnamed": 0, "threads": 2, "in": 1, "out": 1, "no_ask": 1, "deletes": 1, "leaves_out": 1,
                          "record": str(self.tmp / "plan/record.json")})

    def test_a_missing_message_is_refused_and_named_and_the_log_says_why_without_its_text(self):
        self.refused("no answer for owner message %s" % fx.MOVE, messages={k: v for k, v in ALL.items() if k != fx.MOVE})
        row, = self.rows()
        self.assertEqual((row["outcome"], row["exit"], len(row["faults"]), row["record"]), ("refused", 1, 1, str(self.tmp / "plan/record.json")))
        self.assertIn("no answer for owner message %s" % fx.MOVE, row["faults"][0])
        self.assertNotIn("move the export", self.log.read_text(encoding="utf-8"))

    def test_an_empty_or_unknown_answer_does_not_count(self):
        for answer in ("", "in:", "in: ", "no ask", "done: yes", 7, None):
            with self.subTest(answer=answer):
                self.refused("no answer for owner message %s" % fx.MOVE, messages={**ALL, fx.MOVE: answer})

    def test_an_agents_message_is_not_asked_for_and_cannot_be_named(self):
        self.refused("no owner message in these threads and this window has the id: thread-1@2030-01-01T10:01:00.000Z",
                     messages={**ALL, "thread-1@2030-01-01T10:01:00.000Z": "in: somewhere"})

    def test_out_must_name_a_leaves_out_item(self):
        self.refused("leaves_out has no item with this exact text: Colours", messages={**ALL, fx.COLOUR: "out: Colours"})

    def test_both_lists_are_required_and_an_empty_list_says_nothing(self):
        self.refused("deletes must be a list of texts", deletes=None)
        self.refused("leaves_out must be a list of texts", leaves_out=None, messages={**ALL, fx.COLOUR: "no ask: x"})
        self.refused("deletes must be a list of texts", deletes=[" "])
        r = self.check(deletes=[], leaves_out=[], messages={**ALL, fx.COLOUR: "in: x"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Deletes nothing. Leaves out nothing.", r.stdout)

    def test_an_item_must_be_in_the_text_of_the_page(self):
        for item in ("The new job", "only in a comment", "only in the script", "only-in-the-style", "only in the title", "only in an attribute"):
            with self.subTest(item=item):
                self.refused("the plan page does not show this deletes item: " + item, deletes=[item])

    def test_the_line_shows_every_item_even_one_the_page_hides(self):
        """Styling can hide text the check finds, so the line, which goes on the card, carries both lists in full."""
        page = fx.PAGE.replace("<ul>", '<p hidden>The nightly report</p><p style="display:none">A dark theme</p><ul>')
        r = self.check(page=page, deletes=["The nightly report"], leaves_out=["Colours on the dashboard", "A dark\n theme"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Deletes 1: The nightly report. Leaves out 2: Colours on the dashboard; A dark theme.", r.stdout)

    def test_a_markdown_page_works_and_its_comments_do_not_count(self):
        page = "# Plan\n- The old `export` job\n  & its timer for <name>\n- Colours on the **dashboard**\n<!-- hidden -->\n"
        r = self.check(page=page, name="plan.md", deletes=["The old export job & its timer for <name>"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.refused("does not show this deletes item: hidden", page=page, name="plan.md", deletes=["hidden"])

    def test_an_item_that_differs_by_one_character_is_not_on_the_page(self):
        """A file name keeps its underscores, stars and dashes: the page must name the very thing that the record says is deleted."""
        html = "<p>It goes: <code>apikey.json</code>, <b>*.log</b><br>and the old<br>job.</p>"
        markdown = "It goes: `apikey.json`, `*.log` and *the* __old__ job, _all_ of it, a_b_c."
        for name, page in (("plan.html", html), ("plan.md", markdown)):
            for item in ("api_key.json", "key.json", "apikey.js", "apikey", ".log", "*.logs", "* .log", "oldjob"):
                with self.subTest(name=name, item=item):
                    self.refused("does not show this deletes item: " + item, page=page + " Colours on the dashboard", name=name, deletes=[item])
            r = self.check(page=page + " Colours on the dashboard", name=name, deletes=["apikey.json", "*.log", "old job"])
            self.assertEqual(r.returncode, 0, r.stderr)
        r = self.check(page=markdown + " Colours on the dashboard", name="plan.md", deletes=["`apikey.json`", "the old job, all of it, a_b_c"])
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_the_answers_are_printed_so_two_records_that_differ_only_there_read_differently(self):
        swapped = self.check(messages={**ALL, fx.MOVE: "no ask: chat", fx.THANKS: "in: the end"})
        self.assertEqual(swapped.returncode, 0, swapped.stderr)
        self.assertIn('- "Please move the export first" -> no ask: chat\n', swapped.stdout)
        self.assertIn('- "thanks" -> in: the end\n', swapped.stdout)
        self.assertNotEqual(swapped.stdout, self.check().stdout)

    def test_what_cannot_be_read_is_refused(self):
        self.refused("no T3 store", home=self.tmp / "nowhere")
        self.refused("holds no user messages for thread thread-9", threads=["thread-1", "thread-9"])
        self.refused("the plan page cannot be read", plan="gone.html")
        self.refused("threads must be a list", threads=[])
        self.refused("since and until must be ISO times", since="yesterday")
        self.refused("the record must be one JSON object", messages=None)
        r = self.run_cmd("check", self.tmp / "gone.json")
        self.assertEqual((r.returncode, "the record cannot be read" in r.stderr), (1, True))
        self.assertIn("the record cannot be read", self.rows()[-1]["faults"][0])

    def test_the_log_never_holds_a_value_from_the_record(self):
        """A planner can paste an owner's message anywhere in the record. The printed fault shows it; the log does not."""
        said = "Please move the export first"
        for change in ({"messages": {**ALL, fx.COLOUR: "out: " + said}}, {"messages": {**ALL, fx.COLOUR: said}}, {"messages": {**ALL, said: "in: x"}},
                       {"deletes": [said]}, {"leaves_out": [said]}, {"threads": ["thread-1", said]}, {"plan": said}, {"since": said}):
            with self.subTest(change=change):
                self.assertEqual(self.check(**change).returncode, 1)
                self.assertTrue(self.rows()[-1]["faults"])
                self.assertNotIn(said, self.log.read_text(encoding="utf-8"))
        for args in ((said,), ("check", "a.json", said)):
            self.assertEqual(self.run_cmd(*args).returncode, 2)
            self.assertNotIn(said, self.log.read_text(encoding="utf-8"))

    def test_a_call_with_the_wrong_arguments_leaves_a_row_that_says_so(self):
        self.assertEqual(self.run_cmd("check").returncode, 2)
        row, = self.rows()
        self.assertEqual((row["outcome"], row["exit"], row["faults"]), ("usage-error", 2, ["the following arguments are required: record"]))

    def test_a_window_with_no_owner_message_is_refused(self):
        self.refused("the owner wrote nothing", since="2030-02-01T00:00:00Z", until="2030-02-02T00:00:00Z")

    def test_a_message_with_no_author_needs_an_answer_too_and_the_summary_counts_it(self):
        home = fx.store(self.tmp / "unnamed", (*fx.TURNS, ("thread-1", "2030-01-01T10:30:00.000Z", "system", "Another")))
        key = "thread-1@2030-01-01T10:30:00.000Z"
        self.refused("no answer for owner message %s" % key, home=home)
        r = self.check(home=home, messages={**ALL, key: "no ask: an automatic note"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("4 owner messages (1 with no author in T3) from 2 threads", r.stdout)
        self.assertEqual(self.rows()[-1]["unnamed"], 1)
        self.refused("the owner wrote nothing", home=home, since="2030-01-01T10:30:00Z", until="2030-01-01T10:30:01Z")

    def test_two_messages_with_one_id_are_refused(self):
        for who in ("system", "user"):
            with self.subTest(who=who):
                home = fx.store(self.tmp / who, (*fx.TURNS, ("thread-1", "2030-01-01T10:00:00.000Z", who, "Another")))
                self.refused("two owner messages share the id", home=home)

    def test_a_reply_to_quoted_lines_shows_the_owners_words_in_full_and_the_quotes_but_no_link(self):
        """T3 keeps a comment on quoted lines inside the quote's link; words typed below a quote are outside it."""
        def quote(text, **comment):
            place = {"text": text, "start": 10, "end": 40, "prefix": "words before ", "suffix": " words after"}
            return "[Assistant quote](t3-citation://v1/environment/thread-1/message%%3A1?%s)" % urllib.parse.urlencode({**place, **comment})
        line, answer = "Shall the export move first (step 1)? " * 5, "Yes, but keep\nthe old file & its [name] (100%) until Friday. " * 5
        said = quote(line, comment=answer) + quote("Then the colours?", comment="no") + "\n\n" + quote("Is that all?") + "\nThat is all."
        home = fx.store(self.tmp / "quotes", [(thread, at, who, said if "export first" in text else text.replace("colour", "colour " + line) if "colour" in text else text) for thread, at, who, text in fx.TURNS])
        words = " ".join(answer.split())
        r = self.check(home=home)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('\n- "[on: %s...] %s [on: Then the colours?] no [on: Is that all?] That is all." -> in: the first line\n' % (line[:100], words), r.stdout)
        self.assertIn('\n- "%s..." -> out: Colours' % ("Also colour " + line)[:100], r.stdout, "a message without quotes still shows its first characters")
        self.assertNotIn("t3-citation", r.stdout)
        drafted = self.run_cmd("draft", "--plan", self.tmp / "plan/plan.html", "--threads", "thread-1", "--since", fx.WINDOW["since"], "--until", fx.WINDOW["until"], home=home)
        text = json.loads(drafted.stdout)["text"][fx.MOVE]
        self.assertIn("[on: %s] %s" % (line.strip(), answer), text)
        self.assertNotIn("t3-citation", text)

    def test_a_draft_lists_every_owner_message_and_is_refused_until_it_is_filled_in(self):
        page = fx.record(self.tmp / "plan").with_name("plan.html")
        r = self.run_cmd("draft", "--plan", page, "--threads", "thread-1", "thread-2", "--since", fx.WINDOW["since"], "--until", fx.WINDOW["until"])
        self.assertEqual(r.returncode, 0, r.stderr)
        made = json.loads(r.stdout)
        self.assertEqual(made["messages"], {fx.MOVE: "", fx.COLOUR: "", fx.THANKS: ""})
        self.assertEqual(made["text"][fx.MOVE], "Please move the export first")
        path = self.tmp / "draft.json"
        path.write_text(r.stdout, encoding="utf-8")
        self.assertEqual(self.run_cmd("check", path).returncode, 1)
        path.write_text(json.dumps({**made, "deletes": [], "leaves_out": ["Colours on the dashboard"], "messages": ALL}), encoding="utf-8")
        done = self.run_cmd("check", path)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("move the export", self.log.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
