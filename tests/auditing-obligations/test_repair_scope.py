"""repair_scope.py: code applies a reader's exact changes, the rest goes to the repairer, and `scope` puts back what the repairer changed outside the cited lines.

Run: python3 tests/auditing-obligations/test_repair_scope.py
"""
import support  # first: keeps the run out of the real log
import json
import os
import tempfile
import unittest
from pathlib import Path

DOC = "# Title\n\nTotal is 5 rows.\nThe page holds A and B.\n\n## Waits list\n\nrow one\nrow two\n\n## End\n\nlast\n"


class Case(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp(prefix="repair-scope-")
        self.addCleanup(__import__("shutil").rmtree, self.td, True)
        self.file = os.path.join(self.td, "doc.md")
        self.reports = {}

    def put(self, name, data):
        p = os.path.join(self.td, name)
        Path(p).write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
        return p

    def plan(self, doc=DOC, failed="precision", lacking="", reports=None, check_exit=0, **kw):
        data = doc if isinstance(doc, bytes) else doc.encode("utf-8")
        self.put("doc.md", data)
        self.src = self.put("src-doc.md", data)
        paths = []
        for check, body in (reports or self.reports).items():
            paths.append(self.put(f"{check}-r1.md", body))
        r = support.run("repair_scope.py", "plan", "--file", self.file, "--source", self.src, "--reports", *paths, "--failed", failed, "--lacking", lacking,
                        "--pre", os.path.join(self.td, "pre.md"), "--out", os.path.join(self.td, "plan.json"), **kw)
        self.assertEqual(r.returncode, check_exit, r.stderr)
        return json.loads(r.stdout) if r.returncode == 0 else None

    def scope(self, new_text, plan_name="plan.json"):
        Path(self.file).write_bytes(new_text if isinstance(new_text, bytes) else new_text.encode("utf-8"))
        res = os.path.join(self.td, "RESULT.md")
        r = support.run("repair_scope.py", "scope", "--file", self.file, "--pre", os.path.join(self.td, "pre.md"), "--plan", os.path.join(self.td, plan_name), "--result", res)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout), Path(res).read_text()

    def text(self):
        return Path(self.file).read_bytes().decode("utf-8", "surrogateescape")


def ids(rows):
    return [(r["check"], r["index"]) for r in rows]


class Plan(Case):
    def test_an_exact_change_is_applied_on_its_cited_line_only_and_nothing_goes_to_the_repairer(self):
        self.reports = {"precision": 'Repairs\n1. [MATERIAL] Line 3: Change "5 rows" to "6 rows" (the table has 6).\n'}
        out = self.plan()
        self.assertEqual((ids(out["mechanical_applied"]), out["agent_items"], out["allowed_lines"]), ([("precision", 1)], [], []))
        self.assertEqual(self.text(), DOC.replace("5 rows", "6 rows"))
        self.assertEqual(Path(self.td, "pre.md").read_text(), self.text())

    def test_two_items_on_one_line_apply_in_order_and_a_later_item_whose_old_is_gone_goes_to_the_repairer(self):
        self.reports = {"precision": 'Repairs\n1. Line 3: Change "5 rows" to "6 rows"\n2. Line 3: Change "5 rows" to "7 rows"\n3. Line 3: Change "Total" to "Sum"\n'}
        out = self.plan()
        self.assertEqual(ids(out["mechanical_applied"]), [("precision", 1), ("precision", 3)])
        self.assertEqual([i["index"] for i in out["agent_items"]], [2])
        self.assertEqual(self.text().splitlines()[2], "Sum is 6 rows.")
        self.assertEqual(out["allowed_lines"], [3])

    def test_an_ambiguous_or_absent_old_a_newline_in_new_or_a_non_clean_clause_goes_to_the_repairer_and_nothing_is_applied(self):
        self.reports = {"precision": 'Repairs\n1. Lines 3-4: Change "a" to "C"\n2. Line 3: Change "nine rows" to "6 rows"\n3. Line 3: Change "5 rows" to "6\nrows"\n4. Line 3: Change "5 rows" to "6 rows", "x"\n'}
        out = self.plan()
        self.assertEqual(out["mechanical_applied"], [])
        self.assertEqual([i["index"] for i in out["agent_items"]], [1, 2, 3, 4])
        self.assertEqual(self.text(), DOC)

    def test_a_multi_clause_item_applies_all_clauses_or_none(self):
        self.reports = {"precision": 'Repairs\n1. Lines 3-4: Change "5 rows" to "6 rows" and change "A and B" to "A, B and C".\n2. Lines 3-4: Change "6 rows" to "7 rows" and change "nowhere" to "x".\n'}
        out = self.plan()
        self.assertEqual(ids(out["mechanical_applied"]), [("precision", 1)])
        self.assertEqual([i["index"] for i in out["agent_items"]], [2])
        self.assertIn("A, B and C", self.text())
        self.assertIn("6 rows", self.text())

    def test_a_deletion_applies_and_is_never_already_applied(self):
        self.reports = {"precision": 'Repairs\n1. Line 4: Change "The page holds A and B." to "".\n2. Line 3: Change "Total is 5 rows." to "Total is 5 rows."\n'}
        out = self.plan()
        self.assertEqual(ids(out["mechanical_applied"]), [("precision", 1)])
        self.assertEqual(out["already_applied"], [])
        self.assertEqual(self.text().splitlines()[3], "")

    def test_already_applied_is_a_clean_single_clause_item_whose_new_is_on_the_cited_line_and_old_is_gone(self):
        self.reports = {"precision": 'Repairs\n1. Line 3: Change "5 rows" to "Total"\n2. Line 3: Change "Totally" to "Total"\n3. Line 3: Change "xx" to "Total" and change "yy" to "zz".\n'}
        out = self.plan()
        self.assertEqual(ids(out["mechanical_applied"]), [("precision", 1)])
        self.assertEqual(ids(out["already_applied"]), [("precision", 2)])
        self.assertEqual([i["index"] for i in out["agent_items"]], [3])

    def test_a_trivial_item_is_applied_only_when_it_shares_a_line_with_a_material_item(self):
        self.reports = {"precision": 'Repairs\n1. [MATERIAL] Line 3: Change "5 rows" to "6 rows"\n2. [TRIVIAL] Line 3: Change "Total" to "Sum"\n3. [TRIVIAL] Line 4: Change "A" to "C"\n'}
        out = self.plan()
        self.assertEqual(ids(out["mechanical_applied"]), [("precision", 1), ("precision", 2)])
        self.assertEqual(self.text().splitlines()[3], "The page holds A and B.")

    def test_the_smaller_conflicting_change_wins_and_the_loser_reaches_nobody(self):
        self.reports = {"precision": 'Repairs\n1. Line 3: Change "Total is 5 rows." to "Total is 6 rows."\n', "facts": 'Repairs\n1. Line 3: Change "Total is 5 rows." to "Totals: 5 rows in all of the tables."\n'}
        out = self.plan(failed="precision,facts")
        self.assertEqual(ids(out["mechanical_applied"]), [("precision", 1)])
        self.assertEqual(ids(out["conflict_skipped"]), [("facts", 1)])
        self.assertEqual(out["agent_items"], [])

    def test_a_cite_less_item_uses_the_one_line_holding_its_old_and_otherwise_is_listed_not_sent(self):
        self.reports = {"precision": 'Repairs\n1. Change "5 rows" to "6 rows"\n2. fix the tone\n3. Change "row" to "line"\n'}
        out = self.plan()
        self.assertEqual(ids(out["mechanical_applied"]), [("precision", 1)])
        self.assertEqual(ids(out["uncited"]), [("precision", 2), ("precision", 3)])
        self.assertEqual(out["agent_items"], [])

    def test_a_cite_to_another_document_is_not_a_line_and_an_out_of_range_line_is_ignored(self):
        self.reports = {"precision": 'Repairs\n1. Evidence line 4: Change "5 rows" to "6 rows" (also line 999)\n'}
        out = self.plan()
        self.assertEqual(ids(out["mechanical_applied"]), [("precision", 1)])  # no cite: the unique old decides, and it names line 3
        self.assertEqual(self.text().splitlines()[2], "Total is 6 rows.")

    def test_a_recall_item_is_never_applied_it_goes_to_the_repairer_with_its_words_and_source(self):
        words = 'Line 3: add the missing total. Evidence: src/totals.py:10. Change "5 rows" to "6 rows".'
        self.reports = {"recall": f"Repairs\n1. [MATERIAL] {words}\n"}
        out = self.plan(failed="recall")
        self.assertEqual(out["mechanical_applied"], [])
        self.assertEqual(self.text(), DOC)
        (item,) = out["agent_items"]
        self.assertEqual((item["check"], item["cites"], item["text"]), ("recall", [3], "[MATERIAL] " + words))
        self.assertIn("Evidence: src/totals.py:10. Change \"5 rows\" to \"6 rows\".", item["sources"])
        self.assertEqual(out["allowed_lines"], [3])

    def test_a_recall_item_with_no_line_needs_a_heading_of_the_file_else_it_is_listed_not_applied_no_anchor(self):
        self.reports = {"recall": "Repairs\n1. Add the missing row F-24 to the table.\n2. Under Waits list: add the missing row.\n"}
        out = self.plan(failed="recall")
        self.assertEqual(ids(out["not_applied_no_anchor"]), [("recall", 1)])
        (item,) = out["agent_items"]
        self.assertEqual((item["index"], item["cites"], item["anchor"]), (2, [], {"heading_line": 6, "last_line": 9}))
        self.assertEqual((out["allowed_lines"], out["insert_anchors"]), ([], [6, 9]))

    def test_the_items_of_a_passing_check_are_dropped_and_win_no_conflict(self):
        self.reports = {"precision": 'Repairs\n1. Line 3: Change "Total is 5 rows." to "Total is 6 rows."\n', "recall": 'Repairs\n1. Line 3: Change "Total is 5 rows." to "Total is 5."\n', "facts": 'Repairs\n1. [TRIVIAL] Line 4: wording\n'}
        out = self.plan(failed="precision")
        self.assertEqual((ids(out["mechanical_applied"]), out["conflict_skipped"], out["agent_items"]), ([("precision", 1)], [], []))

    def test_a_failed_check_with_no_report_or_no_items_is_unscoped_and_sent_to_nobody(self):
        self.reports = {"precision": "the reader wrote prose only\n"}
        out = self.plan(failed="precision,facts", lacking="recall")
        self.assertEqual(out["unscoped_checks"], ["precision", "facts"])
        self.assertEqual(out["agent_items"], [])

    def test_allowed_lines_are_the_cites_of_the_agent_items_only(self):
        self.reports = {"precision": 'Repairs\n1. Line 3: Change "5 rows" to "6 rows"\n2. Lines 8-9 and line 4: reword both rows\n3. Line 4: Change "A" to "C"\n'}
        out = self.plan()
        self.assertEqual(out["allowed_lines"], [4, 8, 9])  # not line 3, which code changed

    def test_a_second_plan_from_the_same_copy_applies_nothing_twice_and_a_changed_file_is_refused(self):
        self.reports = {"precision": 'Repairs\n1. Line 3: Change "5 rows" to "6 rows"\n'}
        first = self.plan()
        again = support.run("repair_scope.py", "plan", "--file", self.file, "--source", self.src, "--reports", os.path.join(self.td, "precision-r1.md"), "--failed", "precision", "--lacking", "",
                            "--pre", os.path.join(self.td, "pre.md"), "--out", os.path.join(self.td, "plan.json"))
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(json.loads(again.stdout), first)
        self.assertEqual(self.text(), DOC.replace("5 rows", "6 rows"))
        Path(self.file).write_text("somebody else wrote this\n")
        before = len(support.log_lines())
        r = support.run("repair_scope.py", "plan", "--file", self.file, "--source", self.src, "--reports", os.path.join(self.td, "precision-r1.md"), "--failed", "precision", "--lacking", "",
                        "--pre", os.path.join(self.td, "pre.md"), "--out", os.path.join(self.td, "plan.json"))
        self.assertEqual(r.returncode, 2)
        self.assertIn("changed since it was read", r.stderr)
        self.assertEqual(Path(self.file).read_text(), "somebody else wrote this\n")
        (row,) = support.log_lines()[before:]
        self.assertEqual((row["script"], row["outcome"], row["check"]), ("repair_scope.py", "refused", "plan"))

    def test_crlf_a_missing_final_newline_and_bytes_that_are_not_utf8_round_trip(self):
        self.reports = {"precision": 'Repairs\n1. Line 2: Change "5 rows" to "6 rows"\n'}
        doc = b"head\r\nTotal is 5 rows.\r\ncaf\xe9 \xff\r\nno final newline"
        self.plan(doc=doc)
        self.assertEqual(Path(self.file).read_bytes(), doc.replace(b"5 rows", b"6 rows"))

    def test_it_runs_from_any_folder_under_isolated_mode(self):
        self.reports = {"precision": 'Repairs\n1. Line 3: Change "5 rows" to "6 rows"\n'}
        out = self.plan(cwd="/")
        self.assertEqual(ids(out["mechanical_applied"]), [("precision", 1)])

    def test_the_live_state_value_is_the_first_line_cut_at_a_parenthesis_a_dash_or_a_semicolon(self):
        self.reports = {"precision": "Repairs\n1. Line 4: tidy\n"}
        for body, want in (("Live state read at: 2026-12-07 09:00 PST (a note)\n", "2026-12-07 09:00 PST"), ("**Live state read at:** 2026-12-07 — later\n", "2026-12-07"), ("none\n", "")):
            out = self.plan(doc=body + DOC)
            self.assertEqual(out["live_state"], want)


class Scope(Case):
    def planned(self, report='Repairs\n1. Line 4: reword the page row\n2. Line 3: Change "5 rows" to "6 rows"\n', **kw):
        self.reports = {"precision": report}
        return self.plan(**kw)

    def test_a_change_on_a_cited_line_is_kept_and_an_edit_on_an_uncited_line_is_put_back(self):
        self.planned()
        lines = self.text().splitlines()
        lines[3] = "The page holds A, B and C."  # cited: kept
        lines[7] = "row ONE"  # not cited: put back
        out, md = self.scope("\n".join(lines) + "\n")
        self.assertEqual(out["out_of_scope_reverted"], 1)
        self.assertEqual(out["reverted"], [{"kind": "replace", "pre_line": 8, "lines": 1}])
        self.assertIn("The page holds A, B and C.", self.text())
        self.assertIn("row one", self.text())
        self.assertIn("- Lines put back (out of scope): 1", md)

    def test_a_line_code_changed_is_not_allowed_to_the_repairer_unless_an_agent_item_cites_it(self):
        self.planned()
        out, _ = self.scope(self.text().replace("6 rows", "7 rows"))
        self.assertEqual(out["out_of_scope_reverted"], 1)
        self.assertIn("6 rows", self.text())

    def test_an_insert_next_to_a_cited_line_is_kept_and_one_elsewhere_is_put_back_and_counted_with_its_anchor(self):
        self.planned()
        lines = self.text().split("\n")
        lines.insert(4, "an added row")  # after cited line 4
        out, _ = self.scope("\n".join(lines))
        self.assertEqual(out["out_of_scope_reverted"], 0)
        self.assertIn("an added row", self.text())
        lines = self.text().split("\n")
        lines.insert(10, "zzz\nyyy")  # after "row one": not cited
        out, md = self.scope("\n".join(lines))
        self.assertEqual(out["reverted"], [{"kind": "insert", "pre_line": 9, "lines": 2}])
        self.assertEqual(out["out_of_scope_reverted"], 2)
        self.assertNotIn("zzz", self.text())
        self.assertIn("insert at line", md)

    def test_an_insert_only_edit_at_the_end_of_the_file_is_put_back_and_counted(self):
        self.planned()
        out, _ = self.scope(self.text() + "an appended claim\n")
        self.assertEqual((out["out_of_scope_reverted"], out["reverted"][0]["kind"]), (1, "insert"))
        self.assertNotIn("appended", self.text())

    def test_a_delete_of_an_uncited_line_is_put_back_and_a_block_that_holds_an_uncited_line_is_put_back_whole(self):
        self.planned()
        lines = self.text().split("\n")
        del lines[7]
        out, _ = self.scope("\n".join(lines))
        self.assertEqual((out["out_of_scope_reverted"], out["reverted"][0]["kind"]), (1, "delete"))
        self.assertEqual(self.text(), Path(self.td, "pre.md").read_text())
        lines = self.text().split("\n")
        lines[3:5] = ["one merged line"]  # replaces cited line 4 and blank line 5
        out, _ = self.scope("\n".join(lines))
        self.assertEqual(self.text(), Path(self.td, "pre.md").read_text())
        self.assertEqual(out["out_of_scope_reverted"], 2)

    def test_a_recall_anchor_allows_an_insert_after_the_heading_and_after_the_last_line_of_its_section_only(self):
        self.reports = {"recall": "Repairs\n1. Under Waits list: add the missing row.\n"}
        self.plan(failed="recall")
        lines = self.text().split("\n")
        lines.insert(9, "row three")  # after row two: the last line of the section
        out, _ = self.scope("\n".join(lines))
        self.assertEqual(out["out_of_scope_reverted"], 0)
        self.assertIn("row three", self.text())
        lines = self.text().split("\n")
        lines.insert(12, "elsewhere")
        out, _ = self.scope("\n".join(lines))
        self.assertEqual(out["out_of_scope_reverted"], 1)

    def test_unapplied_is_an_item_whose_new_is_not_on_its_cited_lines_even_when_it_is_elsewhere_in_the_file(self):
        self.reports = {"recall": 'Repairs\n1. Line 4: Change "A and B" to "A and C"\n'}
        self.plan(doc=DOC + "A and C is elsewhere\n", failed="recall")
        out, md = self.scope(self.text())  # a repairer that did nothing: the item's new text is on another line only
        self.assertEqual(ids(out["unapplied"]), [("recall", 1)])
        self.assertIn("recall item 1", md)
        out, _ = self.scope(self.text().replace("A and B", "A and C"))
        self.assertEqual(out["unapplied"], [])

    def test_unapplied_checks_every_clause_and_a_deletion_is_unapplied_while_old_is_still_there(self):
        self.reports = {"precision": 'Repairs\n1. Lines 3-4: Change "5 rows" to "6 rows" and change "A and B" to "A and C".\n2. Line 4: Change "The page holds " to "" and change "x" to "y".\n'}
        out = self.plan()
        self.assertEqual(ids(out["mechanical_applied"]), [("precision", 1)])  # item 2: clause two has no old on the line: it goes to the repairer whole
        self.assertEqual([i["index"] for i in out["agent_items"]], [2])
        out, _ = self.scope(self.text())
        self.assertEqual(ids(out["unapplied"]), [("precision", 2)])
        out, _ = self.scope(self.text().replace("The page holds A and C.", "A and C y."))
        self.assertEqual(out["unapplied"], [])
        out, _ = self.scope(self.text().replace("A and C y.", "The page holds A and C y."))
        self.assertEqual(ids(out["unapplied"]), [("precision", 2)])  # clause one (the deletion) is undone: old is back

    def test_an_insert_directly_before_a_cited_line_is_kept_and_is_not_flagged_unapplied(self):
        self.reports = {"recall": 'Repairs\n1. Line 4: Change "A and B" to "A and C"\n'}
        self.plan(failed="recall")
        lines = self.text().split("\n")
        lines[3] = "The page holds A and C."
        lines.insert(3, "an intro")  # right before cited line 4
        out, _ = self.scope("\n".join(lines))
        self.assertEqual((out["out_of_scope_reverted"], out["unapplied"]), (0, []))
        self.assertIn("an intro", self.text())

    def test_non_clean_and_no_change_agent_items_are_unchecked_not_unapplied(self):
        self.planned(report='Repairs\n1. Line 4: Change `a` to `b`, `c`.\n2. Line 3: reword\n')
        out, _ = self.scope(self.text())
        self.assertEqual((out["unapplied"], ids(out["unchecked"])), ([], [("precision", 1), ("precision", 2)]))

    def test_scope_runs_when_no_agent_ran_and_a_bad_plan_or_missing_pre_is_refused(self):
        self.planned(report='Repairs\n1. Line 3: Change "5 rows" to "6 rows"\n')
        out, _ = self.scope(self.text())
        self.assertEqual((out["out_of_scope_reverted"], out["unapplied"]), (0, []))
        Path(self.td, "bad.json").write_text("{")
        r = support.run("repair_scope.py", "scope", "--file", self.file, "--pre", os.path.join(self.td, "pre.md"), "--plan", os.path.join(self.td, "bad.json"))
        self.assertEqual(r.returncode, 2)
        r = support.run("repair_scope.py", "scope", "--file", self.file, "--pre", os.path.join(self.td, "none.md"), "--plan", os.path.join(self.td, "plan.json"))
        self.assertEqual(r.returncode, 2)

    def test_scope_keeps_crlf_and_odd_bytes_of_an_untouched_file(self):
        self.reports = {"precision": 'Repairs\n1. Line 2: reword\n'}
        doc = b"head\r\nTotal\r\ncaf\xe9\r\nlast"
        self.plan(doc=doc)
        out, _ = self.scope(doc + b"\r\nmore")
        self.assertEqual(out["out_of_scope_reverted"], 2)  # "last" gained a CR and a line followed: one block of 2 lines
        self.assertEqual(Path(self.file).read_bytes(), doc)


if __name__ == "__main__":
    unittest.main()
