"""Where coverage lines go (coverage.py): a PARTIAL fact goes to the line its quote is in, a MISSING fact gets an anchor line, and `coverage.py --merge`
puts each new line after its anchor and edits each PARTIAL line in place. The merge tests run the real CLIs in a temp folder.
Run: python3 -I tests/deriving-readable-docs/test_placement.py"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[2] / "dot_local/share/agent-harness/canonical/skills/deriving-readable-docs"
SCRIPTS = SKILL / "scripts"
sys.path.insert(0, str(SCRIPTS))
import coverage  # noqa: E402
from claims import appendix_lines, split_lines  # noqa: E402
from markers import MARKER, blank_markers  # noqa: E402

GUIDE = """# Guide

## Part 1 Plain
Plain text.

## Part 2 Appendix

## A1 Surfaces
The tool runs from `src/b.py:1`. [A1.aaaa]
Input is read from `src/b.py:3`. [A1.bbbb]
Input is also read from `src/b.py:2`. [A1.cccc]

## A4 Engine
The limit is five `src/a.py:5`. [A4.dddd]
The engine reads input `src/b.py:1`. [A4.eeee]

## A-last Not read
none
"""
A4_DRAFT = "## A4 Engine\nThe limit is five `src/a.py:5`. [A4.dddd]\nThe engine reads input `src/b.py:1`. [A4.eeee]\n"
FILES = {"src/a.py": "".join("line %d\n" % i for i in range(1, 11)), "src/b.py": "one\ntwo\nthree\n"}
FACTS = ("F1 | core | limit | the limit is five | src/a.py:5\n"
         "F2 | detail | run | the engine reads input | src/b.py:1\n")
GRADES = ("F1 | MISSING | -\n"
          "F2 | PARTIAL | \"The engine reads input\"\n")


def cli(script, *args):
    env = dict(os.environ, XDG_STATE_HOME=os.environ["TEST_STATE"])
    return subprocess.run([sys.executable, "-I", str(SCRIPTS / script), *args], capture_output=True, text=True, env=env)


class Repo(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="placement-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = os.path.join(self.tmp, "repo")
        for rel, body in FILES.items():
            Path(self.repo, rel).parent.mkdir(parents=True, exist_ok=True)
            Path(self.repo, rel).write_text(body)
        self.work = os.path.join(self.tmp, "work")
        os.makedirs(self.work)
        self.guide = os.path.join(self.tmp, "GUIDE.md")
        Path(self.guide).write_text(GUIDE)
        self.old = os.environ.get("TEST_STATE")
        os.environ["TEST_STATE"] = os.path.join(self.tmp, "state")
        self.addCleanup(self.restore)

    def restore(self):
        if self.old is None:
            os.environ.pop("TEST_STATE", None)
        else:
            os.environ["TEST_STATE"] = self.old

    def route(self, facts, grades, guide=GUIDE, repo=None):
        """build() on text: (rows by id, counts)."""
        import tempfile as tf
        with tf.TemporaryDirectory() as d:
            f, g = Path(d, "facts.txt"), Path(d, "grades.md")
            f.write_text(facts)
            g.write_text(grades)
            parsed = coverage.read_facts(str(f), repo or self.repo)
            rec = coverage.build(parsed, coverage.read_grades(str(g), parsed), guide, repo or self.repo)
        return {r["id"]: r for r in rec["rows"]}, rec

    def write(self, name, text):
        Path(self.work, name).write_text(text)
        return os.path.join(self.work, name)


def log_rows():
    """The runlog records the CLIs wrote in this test (they write under TEST_STATE)."""
    path = Path(os.environ["TEST_STATE"], "deriving-readable-docs", "log.jsonl")
    return [json.loads(line) for line in path.read_text().splitlines()] if path.is_file() else []


def not_kept(row):
    """Turns the F1 row into an over-budget row: kept false, its anchor named by no kept row."""
    if row["id"] == "F1":
        row["kept"] = False


class RoutingTest(Repo):
    def test_a_partial_fact_is_routed_to_the_line_its_quote_is_in_even_when_another_section_cites_the_file_more(self):
        rows, rec = self.route("F2 | detail | run | the engine reads input | src/b.py:1\n", "F2 | PARTIAL | \"The engine reads input\"\n")
        # A1 cites src/b.py three times and A4 once, so the old rule would send this to A1
        self.assertEqual((rows["F2"]["section"], rows["F2"]["op"], rows["F2"]["anchor"]), ("A4", "edit", "A4.eeee"))
        self.assertEqual((rec["partial_located"], rec["partial_unlocated"], rec["end_anchor"]), (1, 0, 0))

    def test_a_quote_in_several_lines_goes_to_the_line_citing_the_fact_file_then_the_longest_then_the_first(self):
        guide = GUIDE.replace("Input is also read from `src/b.py:2`. [A1.cccc]", "The engine reads input, and more words after it. [A1.cccc]")
        lines = appendix_lines(guide, self.repo)
        raw = guide.split("\n")
        # the quote is in A1.cccc (no cite) and A4.eeee (cites src/b.py): the citing line wins although the other is longer
        hit = coverage.locate_partial("The engine reads input", lines, raw, self.repo, "src/b.py")
        self.assertEqual(hit["ids"][0], "A4.eeee")
        # two citing lines hold the quote: the longer one wins
        guide2 = GUIDE.replace("Input is also read from `src/b.py:2`. [A1.cccc]", "The engine reads input from `src/b.py:2` and more words after it. [A1.cccc]")
        hit = coverage.locate_partial("The engine reads input", appendix_lines(guide2, self.repo), guide2.split("\n"), self.repo, "src/b.py")
        self.assertEqual(hit["ids"][0], "A1.cccc")
        # no citing line, two of the same length: the first in guide order
        guide3 = GUIDE.replace("The engine reads input `src/b.py:1`. [A4.eeee]", "The engine reads input now. [A4.eeee]").replace(
            "Input is also read from `src/b.py:2`. [A1.cccc]", "The engine reads input now. [A1.cccc]")
        hit = coverage.locate_partial("The engine reads input now", appendix_lines(guide3, self.repo), guide3.split("\n"), self.repo, "src/c.py")
        self.assertEqual(hit["ids"][0], "A1.cccc")

    def test_a_partial_quote_in_no_appendix_line_is_missing_and_counted_unlocated(self):
        rows, rec = self.route("F2 | detail | run | the engine reads input | src/b.py:1\n", "F2 | PARTIAL | \"Plain text.\"\n")
        # src/b.py is cited most by A1, so the fact goes to A1, after its nearest line of that file (line 1: A1.aaaa)
        self.assertEqual((rows["F2"]["section"], rows["F2"]["op"], rows["F2"]["anchor"]), ("A1", "new", "A1.aaaa"))
        self.assertEqual((rec["partial_located"], rec["partial_unlocated"]), (0, 1))

    def test_an_unlocated_partial_reads_in_the_to_do_as_a_new_line_row_not_a_partial_edit(self):
        # the writer gets the to-do, so its row must say MISSING and name an after-anchor, never PARTIAL
        rows, rec = self.route("F2 | detail | run | the engine reads input | src/b.py:1\n", "F2 | PARTIAL | \"Plain text.\"\n")
        self.assertEqual((rows["F2"]["state"], rec["partial"], rec["missing"]), ("MISSING", 1, 0))
        rec["guide"] = GUIDE
        row = [l for l in coverage.todo_text("first", rec).split("\n") if l.startswith("- F2 ")][0]
        self.assertIn("- F2 MISSING detail", row)
        self.assertIn("| after [A1.aaaa] |", row)
        self.assertIn('partial, unlocated: guide has "Plain text."', row)
        self.assertNotIn("PARTIAL", row)

    def test_an_unlocated_partial_counts_as_partial_in_the_summary_the_json_and_the_log(self):
        # the grader graded it PARTIAL: the counts, the rate and the log say so, though the to-do row reads MISSING
        facts = self.write("facts.txt", "F2 | detail | run | the engine reads input | src/b.py:1\n")
        grades = self.write("grades.md", "F2 | PARTIAL | \"Plain text.\"\n")
        r = cli("coverage.py", facts, grades, self.guide, self.repo, "--label", "first", "--budget", "1000", "--part1-budget", "1000", "--work", self.work)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("first: 1 facts, covered 0, partial 1, missing 0: 0.0% covered, 100.0% covered or partial", r.stdout)
        rec = json.loads(Path(self.work, "coverage-first.json").read_text())
        self.assertEqual((rec["partial"], rec["missing"], rec["covered_or_partial_percent"]), (1, 0, 100.0))
        self.assertEqual((rec["rows"][0]["grade"], rec["rows"][0]["state"]), ("PARTIAL", "MISSING"))
        row = log_rows()[-1]
        self.assertEqual((row["outcome"], row["partial"], row["missing"], row["partial_unlocated"]), ("ok", 1, 0, 1))
        self.assertNotIn("edit [", row)

    def test_a_missing_fact_is_anchored_after_the_nearest_line_citing_its_file_and_a_range_uses_its_start(self):
        rows, _ = self.route("F1 | core | limit | the limit is five | src/a.py:5\n", "F1 | MISSING | -\n")
        self.assertEqual((rows["F1"]["section"], rows["F1"]["op"], rows["F1"]["anchor"]), ("A4", "new", "A4.dddd"))
        guide = GUIDE.replace("The limit is five `src/a.py:5`. [A4.dddd]", "The limit is five `src/a.py:5`. [A4.dddd]\nRange `src/a.py:8-9`. [A4.gggg]")
        rows, _ = self.route("F1 | core | limit | the limit is five | src/a.py:7\n", "F1 | MISSING | -\n", guide=guide)
        # line 5 is 2 away, the range starts at 8 (1 away); the range's end 9 would tie and go to the earlier line
        self.assertEqual(rows["F1"]["anchor"], "A4.gggg")

    def test_a_missing_fact_in_a_section_with_no_line_of_its_file_is_anchored_by_the_longest_folder_prefix(self):
        Path(self.repo, "docs/other").mkdir(parents=True)
        Path(self.repo, "docs/other/x.md").write_text("x\ny\n")
        Path(self.repo, "docs/readme.md").write_text("# R\n")
        guide = GUIDE.replace("## A-last Not read\nnone\n", "## A5 More surfaces\nThe docs say `docs/readme.md:1`. [A5.ffff]\n\n## A-last Not read\nnone\n")
        rows, _ = self.route("F3 | detail | purpose | the docs | docs/other/x.md:2\n", "F3 | MISSING | -\n", guide=guide)
        # no section cites docs/other/x.md, so it goes to More surfaces; A5.ffff shares the folder `docs`
        self.assertEqual((rows["F3"]["section"], rows["F3"]["anchor"]), ("A5", "A5.ffff"))

    def test_a_missing_fact_with_no_section_lines_is_anchored_at_the_end_and_counted(self):
        Path(self.repo, "src/c.py").write_text("x\ny\n")
        rows, rec = self.route("F9 | detail | flow | a new | src/c.py:1\n", "F9 | MISSING | -\n")
        self.assertEqual((rows["F9"]["section"], rows["F9"]["anchor"]), ("A5", "end"))
        self.assertEqual(rec["end_anchor"], 1)

    def test_a_covered_fact_on_an_uncited_file_gets_no_anchor_and_does_not_count_as_end(self):
        Path(self.repo, "src/c.py").write_text("x\ny\n")
        rows, rec = self.route("F9 | detail | flow | a new | src/c.py:1\n", "F9 | COVERED | \"Plain text.\"\n")
        # COVERED adds no line, so it is not anchored; the uncited file must not inflate end_anchor
        self.assertEqual((rows["F9"]["state"], rows["F9"]["anchor"], rows["F9"]["kept"]), ("COVERED", None, False))
        self.assertEqual((rec["end_anchor"], rec["partial_located"], rec["partial_unlocated"]), (0, 0, 0))


class MergeTest(Repo):
    def prepare(self, cov_lines):
        """Writes A4.md, runs coverage.py for the two facts, writes cov-A4.md with cov_lines and stamps it as a writer does."""
        a4 = self.write("A4.md", A4_DRAFT)
        facts, grades = self.write("facts.txt", FACTS), self.write("grades-first.md", GRADES)
        r = cli("coverage.py", facts, grades, self.guide, self.repo, "--label", "first", "--budget", "1000", "--part1-budget", "1000", "--work", self.work)
        self.assertIn(r.returncode, (0, 1), r.stderr)
        cov = self.write("cov-A4.md", "\n".join(cov_lines) + "\n")
        s = cli("stamp.py", "--avoid", a4, cov)
        self.assertEqual(s.returncode, 0, s.stdout + s.stderr)
        return a4, cov, os.path.join(self.work, "coverage-first.json")

    def merge(self, a4, cov, todo, repo=True):
        args = ["coverage.py", "--merge", a4, cov, "--todo", todo] + (["--repo", self.repo] if repo else [])
        return cli(*args)

    def test_the_real_sequence_places_each_new_line_after_its_anchor_edits_partials_in_place_and_keeps_ids(self):
        a4, cov, todo = self.prepare(["## A4 Engine", "The engine reads input `src/b.py:1`, plainly. [A4.eeee]",
                                      "#### @after A4.dddd", "Retries are capped `src/a.py:5`.", ])
        before = Path(a4).read_text()
        r = self.merge(a4, cov, todo)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        merged = Path(a4).read_text()
        self.assertNotEqual(merged, before)
        lines = split_lines(merged)
        self.assertFalse([l for l in lines if MARKER.match(l)])
        self.assertEqual(lines[1], "The limit is five `src/a.py:5`. [A4.dddd]")
        self.assertIn("Retries are capped `src/a.py:5`.", lines[2])
        self.assertTrue(lines[2].endswith("]"))
        self.assertEqual(lines[3], "The engine reads input `src/b.py:1`, plainly. [A4.eeee]")
        s = cli("stamp.py", a4)
        self.assertIn("0 lines stamped", s.stdout)
        merge_row = [x for x in log_rows() if x["action"] == "coverage-merge"][-1]
        self.assertEqual((merge_row["outcome"], merge_row["edited"], merge_row["inserted"], merge_row["at_end"]), ("ok", 1, 1, 0))
        cov_row = [x for x in log_rows() if x["action"] == "coverage"][-1]
        self.assertEqual((cov_row["outcome"], cov_row["partial_located"], cov_row["partial_unlocated"], cov_row["end_anchor"]), ("ok", 1, 0, 0))

    def refused(self, cov_lines, reason, stamp=True, todo_edit=None):
        """Runs the merge on input it must refuse: exit 1, the reason on stderr and in the log row, A<n>.md byte-identical."""
        a4, cov, todo = self.prepare(cov_lines) if stamp else self.prepare_unstamped(cov_lines)
        if todo_edit:
            data = json.loads(Path(todo).read_text())
            for row in data["rows"]:
                todo_edit(row)
            Path(todo).write_text(json.dumps(data))
        before = Path(a4).read_text()
        logged = len(log_rows())
        r = self.merge(a4, cov, todo)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(reason, r.stderr)
        self.assertEqual(Path(a4).read_text(), before)
        rows = log_rows()[logged:]
        self.assertEqual([(x["action"], x["outcome"]) for x in rows], [("coverage-merge", "refused")])
        self.assertIn(reason, rows[0]["reason"])
        return r

    def prepare_unstamped(self, cov_lines):
        a4 = self.write("A4.md", A4_DRAFT)
        facts, grades = self.write("facts.txt", FACTS), self.write("grades-first.md", GRADES)
        cli("coverage.py", facts, grades, self.guide, self.repo, "--label", "first", "--budget", "1000", "--part1-budget", "1000", "--work", self.work)
        cov = self.write("cov-A4.md", "\n".join(cov_lines) + "\n")
        return a4, cov, os.path.join(self.work, "coverage-first.json")

    def test_an_unstamped_cov_line_refuses_and_leaves_the_section_byte_identical(self):
        self.refused(["## A4 Engine", "The engine reads input `src/b.py:1`, plainly. [A4.eeee]", "#### @after A4.dddd", "Plain new line."], "no id", stamp=False)

    def test_a_cov_line_whose_id_is_only_a_new_row_anchor_is_refused_as_an_edit(self):
        self.refused(["## A4 Engine", "The engine reads input `src/b.py:1`, plainly. [A4.eeee]", "#### @after A4.dddd", "Retries are capped `src/a.py:5`.",
                      "The limit is five `src/a.py:5`. [A4.dddd]"], "not the anchor of a kept edit row")

    def test_a_marker_naming_an_edit_anchor_is_refused(self):
        self.refused(["## A4 Engine", "#### @after A4.eeee", "Retries are capped `src/a.py:5`.", "The engine reads input `src/b.py:1`, plainly. [A4.eeee]"],
                     "names no kept new row")

    def test_a_marker_naming_a_not_kept_over_budget_anchor_is_refused(self):
        self.refused(["## A4 Engine", "The engine reads input `src/b.py:1`, plainly. [A4.eeee]", "#### @after A4.dddd", "Retries are capped `src/a.py:5`."],
                     "names no kept new row", todo_edit=not_kept)

    def test_a_dangling_marker_before_an_edit_line_is_refused(self):
        self.refused(["## A4 Engine", "#### @after A4.dddd", "The engine reads input `src/b.py:1`, plainly. [A4.eeee]"], "dangling")

    def test_a_dangling_marker_before_another_marker_is_refused(self):
        self.refused(["## A4 Engine", "#### @after A4.dddd", "#### @end", "Retries are capped `src/a.py:5`."], "another marker follows")

    def test_a_dangling_marker_at_the_end_of_the_file_is_refused(self):
        self.refused(["## A4 Engine", "The engine reads input `src/b.py:1`, plainly. [A4.eeee]", "#### @after A4.dddd"], "dangling")

    def test_two_new_lines_under_one_marker_are_refused(self):
        self.refused(["## A4 Engine", "The engine reads input `src/b.py:1`, plainly. [A4.eeee]", "#### @after A4.dddd", "One new line.", "Two new line."],
                     "has no marker")  # one marker never covers two lines: the second has none directly before it

    def test_an_extra_heading_in_the_cov_file_is_refused(self):
        self.refused(["## A4 Engine", "### Sub", "The engine reads input `src/b.py:1`, plainly. [A4.eeee]"], "only heading")

    def test_merge_without_repo_is_bad_usage_and_exit_2_and_is_logged_as_refused(self):
        a4, cov, todo = self.prepare(["## A4 Engine", "The engine reads input `src/b.py:1`, plainly. [A4.eeee]"])
        logged = len(log_rows())
        r = self.merge(a4, cov, todo, repo=False)
        self.assertEqual(r.returncode, 2)
        self.assertEqual([(x["action"], x["outcome"], x["reason"]) for x in log_rows()[logged:]], [("coverage-merge", "refused", "usage")])


class MarkerWordsTest(Repo):
    """check_citations.py blanks markers before its checks: a marker adds no word, so --max-words counts the same with or without it."""
    PLAIN = "## A4 Engine\nOne two three four.\nFive six.\n"
    MARKED = "## A4 Engine\nOne two three four.\n#### @after A4.dddd\nFive six.\n"

    def budget(self, text, n):
        doc = self.write("doc.md", text)
        r = cli("check_citations.py", doc, self.repo, "--max-words", str(n))
        return r, r.stdout + r.stderr

    def words(self, text):
        _, out = self.budget(text, 0)
        m = re.search(r"(\d+) words, budget 0", out)
        self.assertIsNotNone(m, out)
        return int(m.group(1))

    def test_a_marker_adds_no_word_under_max_words(self):
        plain = self.words(self.PLAIN)
        self.assertEqual(self.words(self.MARKED), plain)
        _, out = self.budget(self.MARKED, plain)
        self.assertNotIn("words, budget", out)


class EndAnchorTest(Repo):
    def test_an_end_marker_with_no_kept_end_row_is_refused_and_a_kept_end_row_lands_after_the_heading(self):
        Path(self.repo, "src/c.py").write_text("x\ny\n")
        cov = "## A5 More surfaces\n#### @end\nA new fact `src/c.py:1`. [A5.abcd]\n"
        a = "## A5 More surfaces\n\n## A-last Not read\nnone\n"
        with self.assertRaises(coverage.CoverageError) as refused:
            coverage.merge_text(a, cov, [], self.repo)
        self.assertIn("@end", str(refused.exception))
        merged, counts = coverage.merge_text(a, cov, [{"kept": True, "section": "A5", "op": "new", "anchor": "end"}], self.repo)
        self.assertEqual(merged, "## A5 More surfaces\nA new fact `src/c.py:1`. [A5.abcd]\n\n## A-last Not read\nnone\n")
        self.assertEqual(counts, {"edited": 0, "inserted": 0, "at_end": 1})


class BlankMarkerTest(unittest.TestCase):
    def test_a_marker_is_emptied_so_it_adds_no_word_and_no_line_moves(self):
        text = "## A4 Engine\nOne two three.\n#### @after A4.dddd\nFour five.\n"
        blanked = blank_markers(text)
        self.assertEqual(blanked.count("\n"), text.count("\n"))
        self.assertNotIn("@after", blanked)
        self.assertEqual(blanked.split("\n")[3], "Four five.")

    def test_a_marker_with_a_short_id_parses(self):
        self.assertTrue(MARKER.match("#### @after A4.1"))
        self.assertTrue(MARKER.match("#### @end"))
        self.assertFalse(MARKER.match("#### @after nope"))


if __name__ == "__main__":
    unittest.main()
