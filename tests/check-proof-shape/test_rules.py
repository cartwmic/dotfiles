"""Pure zero-mock table tests of the rules (rules.py and lex.py). No I/O in the rules: the test reads fixture text, lexes it and checks
which rule fires on which line. Inputs come from the .fixture files, so this file never holds a literal the rules would match."""
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "dot_local" / "share" / "agent-harness"))
from check_proof_shape import lex, rules  # noqa: E402

FIXTURES = HERE / "fixtures"


def fixture(rel):
    return (FIXTURES / (rel + ".fixture")).read_text(encoding="utf-8")


def all_lines(text):
    return set(range(1, text.count("\n") + 2))


class RuleTable(unittest.TestCase):
    def test_python_eof_without_newline(self):
        for text in ("x = 1", "if True:\n    x = 1"):
            with self.subTest(text=text):
                tokens = lex.lex("py", text).toks
                self.assertEqual(tokens, lex.lex("py", text + "\n").toks)
                self.assertEqual(tokens[-1].end, len(text))

    def test_pi_stand_in_is_refused_on_the_port_line(self):
        index = lex.lex("ts", fixture("pi/dot_pi/private_agent/extensions/seat-guard/index.ts"))
        test_text = fixture("pi/dot_pi/private_agent/extensions/seat-guard/index.test.ts")
        found = rules.refusals("ts", lex.lex("ts", test_text), all_lines(test_text), [(index, "ts")])
        self.assertIn(rules.PORT, [rule for rule, _ in found])

    def test_watchdog_store_write_is_refused(self):
        text = fixture("watchdog/tests/replays/obl-open/ledger_journey.py")
        found = rules.refusals("py", lex.lex("py", text), all_lines(text), [], under_tests=True)
        self.assertIn(rules.STORE, [rule for rule, _ in found])

    def test_pure_zero_mock_test_is_accepted(self):
        text = fixture("accept/pure/tests/pure/watchdog-title.test.ts")
        module = fixture("accept/pure/tests/pure/watchdog-title.ts")
        found = rules.refusals("ts", lex.lex("ts", text), all_lines(text), [(lex.lex("ts", module), "ts")], under_tests=True)
        self.assertEqual(found, [])

    def test_mock_word_in_a_comment_or_string_is_not_a_mock(self):
        text = '# from unittest import mock\nNOTE = "unittest.mock"\n'
        self.assertEqual(rules.refusals("py", lex.lex("py", text), all_lines(text), []), [])

    def test_curl_is_refused_only_in_command_position_under_tests(self):
        text = 'import subprocess\nsubprocess.run(["curl", "x"])\n'
        self.assertEqual(rules.refusals("py", lex.lex("py", text), {2}, [], under_tests=True)[0][0], rules.BUILD)
        self.assertEqual(rules.refusals("py", lex.lex("py", text), {2}, [], under_tests=False), [])

    def test_only_added_lines_are_judged(self):
        sql = "UPDATE " + "orchestration_v2_" + "threads SET x = 1"  # built from parts so this file holds no store write
        text = 'import sqlite3\nsqlite3.connect(":memory:").execute("' + sql + '")\n'
        self.assertEqual(rules.refusals("py", lex.lex("py", text), {1}, []), [])
        self.assertEqual(rules.refusals("py", lex.lex("py", text), {2}, [])[0][0], rules.STORE)

    def test_docstring_is_masked(self):
        text = 'def f():\n    """from unittest import mock"""\n'
        self.assertNotIn("mock", lex.lex("py", text).masked)

    def test_a_nested_f_string_is_one_string_token(self):
        # Python 3.12 emits the inner f-string's own start and end inside the outer one; the lexer counts them, so the outer stays one string.
        text = "x = f\"a{f'b{c}'}d\" + y\n"
        toks = [(t.kind, t.value) for t in lex.lex("py", text).toks]
        self.assertEqual(toks, [("word", "x"), ("punct", "="), ("str", "f\"a{f'b{c}'}d\""), ("punct", "+"), ("word", "y")])

    def test_text_around_a_nested_f_string_is_masked_and_code_after_it_is_still_read(self):
        text = "NOTE = f\"from unittest import mock {f'{c}'} tail\"\n"
        self.assertNotIn("mock", lex.lex("py", text).masked)
        self.assertEqual(rules.refusals("py", lex.lex("py", text), all_lines(text), []), [])
        after = text + "from unittest import mock\n"
        self.assertEqual(rules.refusals("py", lex.lex("py", after), all_lines(after), [])[0][0], rules.MOCK)

    def test_nested_template_and_regex_end_where_they_should(self):
        # the old scanner ended the template at the quoted backtick, and read the regex quote as a string start
        for rel in ("seed/lex-template/tests/lex/lex_template.test.ts", "seed/lex-regex/tests/lex/lex_regex.test.ts"):
            text = fixture(rel)
            self.assertIn("vi.mock(", lex.lex("ts", text).masked, rel)

    def test_format_parameter_type_is_not_a_port(self):
        mod = fixture("accept/format/src/render/render.ts")
        test_text = fixture("accept/format/src/render/render.test.ts")
        found = rules.refusals("ts", lex.lex("ts", test_text), all_lines(test_text), [(lex.lex("ts", mod), "ts")])
        self.assertEqual(found, [])

    def test_object_type_with_a_value_in_an_io_module_is_a_port(self):
        mod = fixture("seed/port-obj/src/store/handle.ts")
        test_text = fixture("seed/port-obj/src/store/handle.test.ts")
        found = rules.refusals("ts", lex.lex("ts", test_text), all_lines(test_text), [(lex.lex("ts", mod), "ts")])
        self.assertIn(rules.PORT, [rule for rule, _ in found])


if __name__ == "__main__":
    unittest.main()
