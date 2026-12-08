"""repair_scope.py: code applies a reader's exact changes, the rest goes to the repairer, and `scope` puts back what the repairer changed outside the cited lines.

Run: python3 tests/auditing-obligations/test_repair_scope.py
"""
import support  # first: keeps the run out of the real log
import json
import os
import re
import sys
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


FIX6 = Path(os.environ.get("VOUCH_FIX6_DIR", "/tmp/vouch-bench-arm-fix/fix6"))  # recorded runs; kept outside the repo, as the recorded-report test of the workflow does
PREC = "Line {n}: a reader said part of this line does not stand. The correction did not pass a second read. Not checked."
RECALL = "Line {n}: a reader said something is missing here. The addition did not pass a second read. Not checked."
HEADS = ("## Applied by code (confirm each is in the file)", "## Sent to the repairer", "## Skipped, conflict: not to be applied (the smaller change wins)", "## Not applied: no cite, no anchor, or no parseable items", "## Already applied")


def numbered(lines):
    return "".join(f"l{i}\n" for i in range(1, lines + 1))


def make_brief(applied=("- none",), sent=("- none",)):
    return "\n\n".join(["\n".join([HEADS[0], *applied]), "\n".join([HEADS[1], *sent]), HEADS[2] + "\n- none", HEADS[3] + "\n- none", HEADS[4] + "\n- none"])


class Confirm(Case):
    """`confirm`: the second read's verdict file decides which changed lines stay; code keeps only CONFIRMED ones and writes the list."""

    def setup_files(self, pre, post, plan=None):
        b = lambda x: x if isinstance(x, bytes) else x.encode("utf-8")
        self.pre_p = self.put("asread.md", b(pre))
        self.post_p = self.put("candidate.md", b(post))
        self.live_p = self.put("live.md", b(post))
        self.plan_p = self.put("plan.json", json.dumps(plan if plan is not None else {"agent_items": [], "checked": []}))

    def keys(self):
        out = os.path.join(self.td, "LINES.md")
        r = support.run("repair_scope.py", "confirm", "--pre", self.pre_p, "--post", self.post_p, "--list", out)
        self.assertEqual(r.returncode, 0, r.stderr)
        return [x for x in Path(out).read_text().split("\n") if x]

    def confirm(self, rows, brief=None, result=None, exit_code=0, verdicts=True):
        v = os.path.join(self.td, "SECOND-READ.md")
        if verdicts:
            Path(v).write_text(rows if isinstance(rows, str) else "\n".join(rows) + "\n")
        for name in ("brief-out.md", "result-out.md"):
            Path(self.td, name).unlink(missing_ok=True)
        args = ["confirm", "--pre", self.pre_p, "--post", self.post_p, "--file", self.live_p, "--plan", self.plan_p, "--verdicts", v]
        if brief is not None:
            Path(self.td, "brief-in.md").write_text(brief)
            args += ["--brief-in", os.path.join(self.td, "brief-in.md"), "--brief", os.path.join(self.td, "brief-out.md")]
        if result is not None:
            Path(self.td, "result-in.md").write_text(result)
            args += ["--result-in", os.path.join(self.td, "result-in.md"), "--result", os.path.join(self.td, "result-out.md")]
        r = support.run("repair_scope.py", *args)
        self.assertEqual(r.returncode, exit_code, r.stderr)
        return (json.loads(r.stdout) if r.returncode == 0 else None), r

    def live(self):
        return Path(self.live_p).read_bytes().decode("utf-8", "surrogateescape")

    # ---- the recorded runs (P1): reports 03, 05 and 06 of the six, the line round 2 called MATERIAL withdrawn ----
    def recorded(self, n, withdraw, sentence, moved):
        run = FIX6 / n / "vouch-out"
        pre, post = run / "r1" / f"report-{n}.md", run / "r2" / f"report-{n}.md"
        if not (pre.is_file() and post.is_file()):
            self.skipTest(f"the recorded run {run} is not on this machine (re-stage the six with scripts/vouch-bench.py stage)")
        self.setup_files(pre.read_bytes(), post.read_bytes(), json.loads((run / "r1" / "REPAIR-PLAN.json").read_text()))
        brief_in = (run / "r1" / "REPAIR-BRIEF.md").read_text()
        result_in = (run / "r1" / "REPAIR-RESULT.md").read_text()
        pl, po = pre.read_bytes().decode().split("\n"), post.read_bytes().decode().split("\n")
        self.assertEqual(len(pl), len(po))  # one-for-one changes: as-read and final numbers agree in these runs
        changed = [i + 1 for i, (a, b) in enumerate(zip(pl, po)) if a != b]
        self.assertEqual(self.keys(), [f"Line {k}" for k in changed])
        rows = [f"Line {k}: " + ("WITHDRAW the reader's replacement is wrong" if k == withdraw else "CONFIRMED") for k in changed]
        out, _ = self.confirm(rows, brief=brief_in, result=result_in)
        want = list(po)
        want[withdraw - 1] = pl[withdraw - 1]  # the as-read bytes are back, every other change stays
        self.assertEqual(self.live(), "\n".join(want).rstrip("\n") + "\n\n- " + sentence.format(n=withdraw) + "\n")
        self.assertEqual((out["judged"], out["confirmed"], out["withdrawn"], out["withdrawn_lines"], out["no_verdict"]), (len(changed), len(changed) - 1, 1, [withdraw], 0))
        self.assertEqual(out["withdrawn_items"], [{"check": moved[0], "index": moved[1]}])
        brief_out = Path(self.td, "brief-out.md").read_text()
        head, _, tail = brief_out.partition("## Withdrawn at the second read: not to be applied\n")
        self.assertTrue(tail, "the new section is in the brief")
        section = tail.split("\n## ", 1)[0]
        self.assertEqual([x for x in section.split("\n") if x.startswith("- ")], [f"- {moved[0]} item {moved[1]} (L{withdraw})"])  # item and line numbers only
        self.assertIn("final file", section)  # the numbers are labelled as final-file lines
        self.assertNotIn(f"- {moved[0]} item {moved[1]} ", head)  # gone from the section it came from
        for item in set(re.findall(r"^- (\w+ item \d+)", brief_in, re.M)) - {f"{moved[0]} item {moved[1]}"}:
            self.assertEqual(brief_out.count(f"- {item}"), brief_in.count(f"- {item}"), item)  # every other item stays where it was
        res = Path(self.td, "result-out.md").read_text()
        self.assertNotIn(f"{moved[0]} item {moved[1]}", [x for x in res.split("\n") if "Unapplied" in x][0])
        self.assertIn(f"- Withdrawn at the second read: {moved[0]} item {moved[1]}\n", res)

    def test_recorded_report_03_line_64_is_withdrawn_and_the_other_changes_stay(self):
        self.recorded("03", 64, RECALL, ("recall", 4))

    def test_recorded_report_05_line_53_is_withdrawn_and_the_other_changes_stay(self):
        self.recorded("05", 53, PREC, ("precision", 1))

    def test_recorded_report_06_line_52_is_withdrawn_and_the_other_changes_stay(self):
        self.recorded("06", 52, RECALL, ("recall", 2))

    # ---- synthetic ----
    def three_changes(self):
        pre = numbered(10)
        post = pre.replace("l3\n", "L3 new\n").replace("l5\n", "L5 new\n").replace("l8\n", "L8 new\n")
        self.setup_files(pre, post)
        return pre, post

    def test_the_keys_are_one_per_changed_line_and_a_changed_line_with_no_row_or_another_word_is_withdrawn(self):
        pre, post = self.three_changes()
        self.assertEqual(self.keys(), ["Line 3", "Line 5", "Line 8"])
        out, _ = self.confirm(["Line 3: CONFIRMED", "Line 5: confirmed", "- **Line 8**: WITHDRAW x"])  # lower-case, and a row that is not in the shape
        self.assertEqual(self.live().split("\n")[:8], ["l1", "l2", "L3 new", "l4", "l5", "l6", "l7", "l8"])
        self.assertEqual((out["confirmed"], out["withdrawn"], out["no_verdict"], out["judged"]), (1, 2, 1, 3))

    def test_a_garbage_word_a_duplicate_row_and_a_row_for_a_line_that_did_not_change_are_not_a_confirmation(self):
        self.three_changes()
        out, _ = self.confirm(["Line 3: CONFIRMED", "Line 3: WITHDRAW", "Line 5: banana", "Line 8: **CONFIRMED** fine", "Line 9: CONFIRMED", "Line 10: WITHDRAW"])
        self.assertEqual(self.live().split("\n")[:8], ["l1", "l2", "l3", "l4", "l5", "l6", "l7", "L8 new"])
        self.assertEqual((out["confirmed"], out["withdrawn"], out["judged"]), (1, 2, 3))

    def test_a_row_is_read_with_a_bullet_or_backticks_and_the_reason_is_never_read(self):
        self.three_changes()
        out, _ = self.confirm(["- Line 3: `CONFIRMED`", "* Line 5: CONFIRMED (the evidence says WITHDRAW for line 8)", "Line 8: WITHDRAW Line 3: WITHDRAW"])
        self.assertEqual(self.live().split("\n")[:8], ["l1", "l2", "L3 new", "l4", "L5 new", "l6", "l7", "l8"])
        self.assertEqual(out["withdrawn_lines"], [8])

    def test_every_key_confirmed_gives_the_repaired_bytes_and_none_confirmed_gives_the_as_read_bytes_plus_the_list(self):
        pre, post = self.three_changes()
        out, _ = self.confirm(["Line 3: CONFIRMED", "Line 5: CONFIRMED", "Line 8: CONFIRMED"])
        self.assertEqual(self.live(), post)
        self.assertEqual((out["withdrawn"], out["withdrawn_lines"]), (0, []))
        self.setup_files(pre, post)
        out, _ = self.confirm("nothing useful here\n")
        self.assertEqual(self.live(), pre + "\n" + "\n".join("- " + RECALL.format(n=n) for n in (3, 5, 8)) + "\n")
        self.assertEqual((out["no_verdict"], out["withdrawn"]), (3, 3))

    def test_no_verdict_file_exits_2_and_leaves_the_file_alone(self):
        self.three_changes()
        _, r = self.confirm("", exit_code=2, verdicts=False)
        self.assertIn("SECOND-READ", r.stderr)
        self.assertEqual(Path(self.live_p).read_bytes(), Path(self.post_p).read_bytes())

    def test_confirm_never_reads_the_live_file_so_a_repeat_run_gives_the_same_bytes(self):
        self.three_changes()
        rows = ["Line 3: CONFIRMED", "Line 5: WITHDRAW", "Line 8: CONFIRMED"]
        self.confirm(rows)
        first = Path(self.live_p).read_bytes()
        Path(self.live_p).write_bytes(b"someone edited the file\n")
        self.confirm(rows)
        self.assertEqual(Path(self.live_p).read_bytes(), first)

    def test_a_block_inserted_next_to_a_confirmed_line_goes_when_it_has_no_row_of_its_own(self):
        pre = numbered(8)
        post = pre.replace("l4\n", "L4 new\nadded one\nadded two\n")  # one replace opcode: a changed line plus two added lines
        self.setup_files(pre, post)
        self.assertEqual(self.keys(), ["Line 4", "After line 4"])
        out, _ = self.confirm(["Line 4: CONFIRMED"])
        self.assertEqual(self.live(), pre + "\n- " + RECALL.format(n=4) + "\n")  # the block goes back whole: it is not kept on the changed line's word
        self.assertEqual((out["judged"], out["confirmed"], out["withdrawn"], out["withdrawn_lines"], out["no_verdict"]), (2, 0, 2, [4], 1))
        self.confirm(["Line 4: CONFIRMED", "After line 4: CONFIRMED"])
        self.assertEqual(self.live(), post)
        self.confirm(["Line 4: CONFIRMED", "After line 4: WITHDRAW"])
        self.assertEqual(self.live(), pre + "\n- " + RECALL.format(n=4) + "\n")

    def test_a_pure_insert_next_to_a_confirmed_line_goes_without_its_own_row_and_stays_with_one(self):
        pre = numbered(8)
        post = pre.replace("l3\n", "L3 new\n").replace("l6\n", "l6\ninserted\n")
        self.setup_files(pre, post)
        self.assertEqual(self.keys(), ["Line 3", "After line 6"])
        self.confirm(["Line 3: CONFIRMED", "Line 6: CONFIRMED"])  # a row for the neighbour line is not a row for the insert
        self.assertEqual(self.live(), pre.replace("l3\n", "L3 new\n") + "\n- " + RECALL.format(n=6) + "\n")
        self.confirm(["Line 3: CONFIRMED", "After line 6: CONFIRMED"])
        self.assertEqual(self.live(), post)

    def test_a_replace_of_unequal_size_and_a_delete_are_kept_or_put_back_whole(self):
        pre = numbered(10)
        post = pre.replace("l2\nl3\n", "two lines became one\n").replace("l7\nl8\n", "")
        self.setup_files(pre, post)
        self.assertEqual(self.keys(), ["Line 2", "Line 3", "Line 7", "Line 8"])
        out, _ = self.confirm(["Line 2: CONFIRMED", "Line 3: WITHDRAW", "Line 7: CONFIRMED", "Line 8: CONFIRMED"])
        self.assertEqual(self.live().split("\n")[:8], ["l1", "l2", "l3", "l4", "l5", "l6", "l9", "l10"])  # block 2-3 back whole (a confirmed line goes with it); the delete stays
        self.assertEqual((out["confirmed"], out["withdrawn"], out["withdrawn_lines"]), (2, 2, [2, 3]))
        out, _ = self.confirm(["Line 2: CONFIRMED", "Line 3: CONFIRMED", "Line 7: CONFIRMED", "Line 8: WITHDRAW"])
        self.assertEqual(self.live().split("\n")[:9], ["l1", "two lines became one", "l4", "l5", "l6", "l7", "l8", "l9", "l10"])
        self.assertEqual(out["withdrawn_lines"], [6, 7])  # numbers in the final file

    def test_the_top_and_the_end_of_the_file_inserts_have_keys_after_line_0_and_the_last_line(self):
        pre = numbered(4)
        post = "top\n" + pre + "bottom\n"
        self.setup_files(pre, post)
        self.assertEqual(self.keys(), ["After line 0", "After line 4"])
        out, _ = self.confirm(["After line 0: WITHDRAW", "After line 4: WITHDRAW"])
        self.assertEqual(self.live(), pre + "\n- " + RECALL.format(n=1) + "\n- " + RECALL.format(n=4) + "\n")  # After line 0 prints Line 1
        self.assertEqual(out["withdrawn_lines"], [1, 4])
        self.confirm(["After line 0: CONFIRMED", "After line 4: WITHDRAW"])
        self.assertEqual(self.live(), "top\n" + pre + "\n- " + RECALL.format(n=5) + "\n")  # the kept top line moved the last line to final line 5

    def test_a_file_with_no_final_newline_gets_the_list_without_one(self):
        self.setup_files("a\nb\nc", "a\nB\nc")
        self.confirm(["Line 2: WITHDRAW"])
        self.assertEqual(self.live(), "a\nb\nc\n\n- " + RECALL.format(n=2))

    def test_a_second_repair_adds_a_second_list_block_after_the_first(self):
        pre = "a\nb\nc\n\n- " + RECALL.format(n=2) + "\n"
        self.setup_files(pre, pre.replace("a\n", "A\n", 1))
        self.confirm(["Line 1: WITHDRAW"])
        self.assertEqual(self.live(), pre + "\n- " + RECALL.format(n=1) + "\n")

    def test_shifted_numbers_a_withdrawn_line_is_listed_by_its_number_in_the_final_file_and_the_brief_says_so(self):
        pre = numbered(12)
        post = pre.replace("l3\n", "l3\nnew a\nnew b\n").replace("l10\n", "L10 changed\n")
        plan = {"agent_items": [{"check": "precision", "index": 2, "cites": [10], "text": "x"}, {"check": "recall", "index": 1, "cites": [], "anchor": {"heading_line": 1, "last_line": 3}, "text": "y"}], "checked": []}
        self.setup_files(pre, post, plan)
        self.assertEqual(self.keys(), ["After line 3", "Line 10"])
        brief = make_brief(sent=["- precision item 2 (/r/p.md)", "  Cites: L10", "  Reader's words: z", "- recall item 1 (/r/r.md)", "  Cites: no line; anchor", "  Reader's words: w"])
        out, _ = self.confirm(["After line 3: CONFIRMED", "Line 10: WITHDRAW"], brief=brief)
        got = self.live().split("\n")
        self.assertEqual(got[11], "l10")  # the as-read line is back at final line 12, not 10
        self.assertEqual(got[3:5], ["new a", "new b"])  # the kept insert is in
        self.assertEqual(got[-3:], ["", "- " + PREC.format(n=12), ""])
        self.assertEqual(out["withdrawn_lines"], [12])
        before, _, section = Path(self.td, "brief-out.md").read_text().partition("## Withdrawn at the second read")
        self.assertIn("- precision item 2 (L12)", section)
        self.assertNotIn("L10", section)
        self.assertIn("final file", section)
        self.assertIn("- recall item 1 (/r/r.md)", before)  # the confirmed insert's item stays

    def test_a_withdrawn_insert_above_a_kept_change_shifts_nothing_and_a_kept_insert_above_a_withdrawn_one_does(self):
        pre = numbered(10)
        post = pre.replace("l2\n", "l2\nup\n").replace("l5\n", "L5 new\n").replace("l8\n", "l8\ndown\n")
        self.setup_files(pre, post)
        self.confirm(["After line 2: WITHDRAW", "Line 5: CONFIRMED", "After line 8: WITHDRAW"])
        self.assertEqual(self.live().split("\n")[4], "L5 new")
        self.assertEqual(self.live().split("\n")[-4:-1], ["", "- " + RECALL.format(n=2), "- " + RECALL.format(n=8)])
        self.confirm(["After line 2: CONFIRMED", "Line 5: CONFIRMED", "After line 8: WITHDRAW"])
        self.assertEqual(self.live().split("\n")[-3:-1], ["", "- " + RECALL.format(n=9)])  # after line 8 is final line 9 once "up" is in

    def test_the_sentence_follows_the_check_that_raised_the_line_and_a_line_cited_by_both_gets_the_precision_one(self):
        pre = numbered(8)
        post = pre.replace("l2\n", "L2\n").replace("l4\n", "L4\n").replace("l6\n", "L6\n")
        plan = {"agent_items": [{"check": "recall", "index": 1, "cites": [2], "text": "a"}, {"check": "facts", "index": 1, "cites": [4], "text": "b"}, {"check": "recall", "index": 2, "cites": [6], "text": "c"},
                                {"check": "recall", "index": 3, "cites": [4], "text": "d"}], "checked": [{"check": "precision", "index": 5, "by": "code", "cites": [6], "clauses": []}]}
        self.setup_files(pre, post, plan)
        self.confirm(["Line 2: WITHDRAW", "Line 4: WITHDRAW", "Line 6: WITHDRAW"])
        self.assertEqual(self.live().split("\n")[-5:-1], ["", "- " + RECALL.format(n=2), "- " + PREC.format(n=4), "- " + PREC.format(n=6)])

    def test_a_withdrawn_code_applied_change_moves_out_of_applied_by_code_and_leaves_a_none_behind(self):
        pre = numbered(6)
        post = pre.replace("l2\n", "L2\n")
        plan = {"agent_items": [], "checked": [{"check": "facts", "index": 1, "by": "code", "cites": [2], "clauses": [{"old": "l2", "new": "L2"}]}]}
        self.setup_files(pre, post, plan)
        brief = make_brief(applied=['- facts item 1 (L2): Change "l2" to "L2"'])
        result = "# Repair result\n\n- Lines put back (out of scope): 0\n- Unapplied (the item's `new` text is not on its cited lines): facts item 1, recall item 3\n- Not checked by code (no clean exact change): none\n"
        out, _ = self.confirm(["Line 2: WITHDRAW"], brief=brief, result=result)
        self.assertEqual(self.live(), pre + "\n- " + PREC.format(n=2) + "\n")
        got = Path(self.td, "brief-out.md").read_text()
        self.assertTrue(got.startswith(HEADS[0] + "\n- none\n\n" + HEADS[1] + "\n- none\n"))
        self.assertIn("- facts item 1 (L2)", got.split("## Withdrawn at the second read")[1])
        self.assertEqual(out["withdrawn_items"], [{"check": "facts", "index": 1}])
        res = Path(self.td, "result-out.md").read_text()
        self.assertIn("(the item's `new` text is not on its cited lines): recall item 3\n", res)
        self.assertIn("- Withdrawn at the second read: facts item 1\n", res)

    def test_a_withdrawn_insert_is_attributed_to_items_by_anchor_and_by_cite_and_the_unattributed_one_gets_the_recall_sentence(self):
        pre = numbered(10)
        post = pre.replace("l2\n", "l2\nins a\n").replace("l6\n", "l6\nins b\n").replace("l9\n", "l9\nins c\n")
        plan = {"agent_items": [{"check": "recall", "index": 1, "cites": [], "anchor": {"heading_line": 1, "last_line": 2}, "text": "a"}, {"check": "facts", "index": 2, "cites": [7], "text": "b"}], "checked": []}
        self.setup_files(pre, post, plan)
        brief = make_brief(sent=["- recall item 1 (/r)", "  Cites: no line", "  Reader's words: a", "- facts item 2 (/f)", "  Cites: L7", "  Reader's words: b"])
        out, _ = self.confirm(["After line 2: WITHDRAW", "After line 6: WITHDRAW", "After line 9: WITHDRAW"], brief=brief)  # 6 is next to the cited line 7; 9 is next to nothing
        self.assertEqual(sorted((x["check"], x["index"]) for x in out["withdrawn_items"]), [("facts", 2), ("recall", 1)])
        self.assertEqual(self.live().split("\n")[-5:-1], ["", "- " + RECALL.format(n=2), "- " + PREC.format(n=6), "- " + RECALL.format(n=9)])
        self.assertIn(HEADS[1] + "\n- none\n", Path(self.td, "brief-out.md").read_text())

    def test_the_brief_is_cut_by_plan_order_so_a_heading_look_alike_in_the_readers_words_does_not_end_an_item(self):
        pre = numbered(6)
        post = pre.replace("l2\n", "L2\n").replace("l4\n", "L4\n")
        plan = {"agent_items": [{"check": "precision", "index": 1, "cites": [2], "text": "t"}, {"check": "facts", "index": 2, "cites": [4], "text": "t"}], "checked": []}
        self.setup_files(pre, post, plan)
        brief = make_brief(sent=["- precision item 1 (/p)", "  Cites: L2", "  Reader's words: first line", "## Not applied: a heading look-alike", "- facts item 9 (not a header)", "last words",
                                 "- facts item 2 (/f)", "  Cites: L4", "  Reader's words: z"])
        self.confirm(["Line 2: WITHDRAW", "Line 4: CONFIRMED"], brief=brief)
        got = Path(self.td, "brief-out.md").read_text()
        self.assertIn(HEADS[1] + "\n- facts item 2 (/f)\n  Cites: L4\n  Reader's words: z\n", got)
        self.assertNotIn("heading look-alike", got)  # the whole block moved, look-alike lines and all
        self.assertIn("- precision item 1 (L2)", got.split("## Withdrawn at the second read")[1])

    def test_a_brief_with_a_missing_header_exits_2_and_changes_nothing(self):
        self.three_changes()
        _, r = self.confirm(["Line 3: WITHDRAW"], brief=HEADS[0] + "\n- none\n", exit_code=2)
        self.assertIn("brief", r.stderr)
        self.assertEqual(Path(self.live_p).read_bytes(), Path(self.post_p).read_bytes())

    def test_a_clean_run_leaves_the_brief_and_the_result_unwritten(self):
        self.three_changes()
        self.confirm(["Line 3: CONFIRMED", "Line 5: CONFIRMED", "Line 8: CONFIRMED"], brief="x", result="y")
        self.assertFalse(Path(self.td, "brief-out.md").exists())
        self.assertFalse(Path(self.td, "result-out.md").exists())

    def test_the_keys_confirm_judges_are_the_keys_the_list_wrote_over_several_shapes_and_each_withheld_key_removes_its_own_text(self):
        shapes = [
            (numbered(8), numbered(8).replace("l2\n", "L2\n").replace("l4\n", "l4\nx\ny\n").replace("l6\nl7\n", "six seven\n")),
            (numbered(6), "top\n" + numbered(6).replace("l3\n", "") + "end\n"),
            (numbered(7), numbered(7).replace("l3\nl4\nl5\n", "a\nb\nc\nd\ne\n")),
        ]
        for pre, post in shapes:
            self.setup_files(pre, post)
            keys = self.keys()
            self.assertTrue(keys)
            out, _ = self.confirm([f"{k}: CONFIRMED" for k in keys])
            self.assertEqual((self.live(), out["judged"], out["withdrawn"]), (post, len(keys), 0), (pre, post))
            for k in keys:
                self.setup_files(pre, post)
                out, _ = self.confirm([f"{x}: CONFIRMED" for x in keys if x != k])
                self.assertGreaterEqual(out["withdrawn"], 1, k)
                self.assertNotEqual(self.live().split("\n- Line")[0].rstrip("\n"), post.rstrip("\n"), k)
            self.setup_files(pre, post)
            out, _ = self.confirm("none\n")
            self.assertTrue(self.live().startswith(pre.rstrip("\n") + "\n"), (pre, post))
            self.assertEqual(out["confirmed"], 0)

    def test_crlf_and_bytes_that_are_not_utf8_round_trip(self):
        pre = b"head\r\nTotal\r\ncaf\xe9\r\nlast"
        post = b"head\r\nSum\r\ncaf\xe9\r\nlast"
        self.setup_files(pre, post)
        self.confirm(["Line 2: CONFIRMED"])
        self.assertEqual(Path(self.live_p).read_bytes(), post)
        self.confirm(["Line 2: WITHDRAW"])
        self.assertEqual(Path(self.live_p).read_bytes(), pre + b"\n\n- " + RECALL.format(n=2).encode())

    def test_rebuild_with_adjacent_off_drops_an_insert_whose_neighbour_is_allowed_and_adjacent_on_keeps_it(self):
        sys.path.insert(0, str(support.SCRIPTS))
        import repair_scope
        pre = ["a", "b", "c", ""]
        post = ["a", "b", "ins", "c", ""]
        self.assertEqual(repair_scope.rebuild(pre, post, {2}, set())[0], post)
        self.assertEqual(repair_scope.rebuild(pre, post, {2}, set(), adjacent=False)[0], pre)
        self.assertEqual(repair_scope.rebuild(pre, post, set(), {2}, adjacent=False)[0], post)

    def test_scope_prints_the_same_keys_for_a_put_back_line_as_before(self):
        self.reports = {"precision": 'Repairs\n1. Line 3: reword\n'}
        self.plan()
        out, _ = self.scope(DOC.replace("The page holds A and B.", "The page holds A and C.").replace("last", "end"))
        self.assertEqual({tuple(sorted(r)) for r in out["reverted"]}, {("kind", "lines", "pre_line")})


if __name__ == "__main__":
    unittest.main()
