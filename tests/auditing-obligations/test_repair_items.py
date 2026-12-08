"""repair_items: the exact-change clauses and the own-file cites that repair_scope.py applies and scopes by (parse_changes, file_lines), and the old fields they must not move.

Run: python3 tests/auditing-obligations/test_repair_items.py
"""
import support  # first: keeps the run out of the real log
import sys
import unittest

sys.path.insert(0, str(support.SCRIPTS))
import repair_items as ri  # noqa: E402

OWN = {"pr-triage.md", "pr-triage.md.numbered"}


def one(text):
    got = ri.parse_changes(text)
    assert len(got) == 1, got
    return got[0]


class ParseChanges(unittest.TestCase):
    def test_a_plain_clause_is_clean(self):
        c = one('1. Line 4: Change "5 rows" to "6 rows" (the table has 6).')
        self.assertEqual((c["old"], c["new"], c["clean"]), ("5 rows", "6 rows", True))

    def test_change_is_matched_in_any_case_and_mixed_cases_give_two_clauses(self):
        self.assertEqual(one('change "a" to "b".')["new"], "b")
        got = ri.parse_changes('Change "a" to "b" and later change "c" to "d".')
        self.assertEqual([(c["old"], c["new"], c["clean"]) for c in got], [("a", "b", True), ("c", "d", True)])
        self.assertLess(got[0]["start"], got[1]["start"])

    def test_old_runs_to_the_closing_delimiter_that_is_followed_by_to(self):
        c = one('Change `holds `x` and `y`` to `holds `x``.')
        self.assertFalse(c["clean"])  # old holds its own delimiter
        self.assertEqual(c["old"], "holds `x` and `y`")

    def test_an_inner_backtick_in_new_makes_the_clause_not_clean(self):
        c = one("Change `owns` to `holds `executable_ci-main-status`, `scripts/ci-linux.sh` and D-7 until`.")
        self.assertFalse(c["clean"])

    def test_a_mis_closed_new_with_another_delimiter_in_the_sentence_tail_is_not_clean(self):
        self.assertFalse(one("Change `a` to `b`, `c`.")["clean"])
        self.assertFalse(one('Change "a" to "b", "c".')["clean"])

    def test_an_empty_new_is_clean_and_means_delete(self):
        c = one('Change "stale words" to "".')
        self.assertEqual((c["old"], c["new"], c["clean"]), ("stale words", "", True))

    def test_curly_quotes_close_with_either_curly_or_straight(self):
        self.assertEqual(one("Change “old” to “new”.")["new"], "new")
        self.assertEqual(one("Change “old\" to \"new”.")["new"], "new")

    def test_a_clause_that_does_not_close_is_not_clean(self):
        self.assertFalse(one('Change "a" to "b').get("clean"))
        self.assertFalse(one('Change "a" and nothing else').get("clean"))

    def test_text_with_no_change_gives_no_clause(self):
        self.assertEqual(ri.parse_changes("Add the missing row. The word change alone is not a clause."), [])


class FileLines(unittest.TestCase):
    def test_a_plain_cite_is_kept_and_ranges_and_lists_expand(self):
        self.assertEqual(ri.file_lines("Line 4 and lines 9-11", OWN), [4, 9, 10, 11])

    def test_report_line_and_page_line_are_the_owners_own_file(self):
        self.assertEqual(ri.file_lines("(report line 143)", OWN), [143])
        self.assertEqual(ri.file_lines("(page line 67)", OWN), [67])

    def test_a_cite_of_another_document_is_dropped(self):
        self.assertEqual(ri.file_lines("Evidence line 89 says so", OWN), [])
        self.assertEqual(ri.file_lines("see PR line 5, log line 6, brief line 7", OWN), [])
        self.assertEqual(ri.file_lines("line 12 of ci.yml says", OWN), [])
        self.assertEqual(ri.file_lines("ci-par.py line 69", OWN), [])
        self.assertEqual(ri.file_lines("`kgate-run1.out` line 3 shows it", OWN), [])  # a name wrapped in backticks or quotes is a name too
        self.assertEqual(ri.file_lines("(`ci-par.py` line 69) and 'kgate-run2.out' line 30", OWN), [])
        self.assertEqual(ri.file_lines("`pr-triage.md` line 59 is wrong", OWN), [59])

    def test_a_cite_of_the_owners_own_file_by_name_is_kept(self):
        self.assertEqual(ri.file_lines("Line 276 of pr-triage.md.numbered says", OWN), [276])
        self.assertEqual(ri.file_lines("Line 276 of /tmp/r1/pr-triage.md.numbered says", OWN), [276])
        self.assertEqual(ri.file_lines("Line 276 of x.numbered says", OWN), [])
        self.assertEqual(ri.file_lines("Line 276 of x.numbered says", {"x.numbered"}), [276])
        self.assertEqual(ri.file_lines("pr-triage.md line 59 is wrong", OWN), [59])

    def test_a_cite_after_an_inline_evidence_or_source_label_is_dropped_and_the_text_before_it_is_kept(self):
        self.assertEqual(ri.file_lines("Line 5: wrong. Evidence: line 89 of the log; source: line 3", OWN), [5])
        self.assertEqual(ri.file_lines("Line 5 is wrong.\nWhy: line 8 says so", OWN), [5, 8])

    def test_lines_is_never_wider_than_the_old_cites_except_for_the_own_name_case(self):
        text = "Line 4, Evidence line 9"
        self.assertEqual(ri._cites(text), [4, 9])
        self.assertEqual(ri.file_lines(text, OWN), [4])


class OldFieldsDoNotMove(unittest.TestCase):
    def test_parse_report_keeps_the_fields_the_gate_and_the_old_brief_read(self):
        report = 'Repairs\n1. [MATERIAL] Line 4 and Evidence line 89: Change "a `b` c" to "d `e` f".\n2. Line 5: fix it\n'
        got = ri.parse_report(report)["items"]
        self.assertEqual([(i["index"], i["severity"], i["lines"]) for i in got], [(1, "material", [4, 89]), (2, "untagged", [5])])
        self.assertEqual(got[0]["change"], {"old": "a `b` c", "new": "d "})  # the old parser's value (cut at the inner backtick), as of 7ae58aba: not edited
        self.assertNotIn("changes", got[0])
        self.assertNotIn("file_lines", got[0])


if __name__ == "__main__":
    unittest.main()
